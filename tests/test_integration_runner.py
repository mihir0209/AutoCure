"""Offline tests of the integration gate. Never launch a real application or DB."""

import asyncio
from contextlib import nullcontext
import io
import json
import math
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from healing.test_runner import TestRun


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scripts import verify_integration
    return verify_integration


def completed(**changes):
    return TestRun(**(dict(exit_code=0, output='observed', duration_seconds=1.5,
                           outcome='completed-pass', tree_stopped=True) | changes))


@pytest.mark.parametrize('text', [None, '', 'bad', 'null', '[]', '{}',
                                 '{"lane":"sqlite","status":"skipped"}',
                                 '{"lane":"redis","status":"passed"}',
                                 '{"lane":"sqlite","status":"passed","error":"partial"}'])
def test_exit_zero_requires_matching_completion(runner, tmp_path, text):
    if text is not None:
        (tmp_path / 'completion.json').write_text(text)
    assert runner._classify(completed(), tmp_path, 'sqlite')[0] == 'failed'


@pytest.mark.parametrize('changes', [dict(error='cleanup failed'), dict(error=''), dict(tree_stopped=False),
                                    dict(outcome='timeout'), dict(outcome='launch-error'),
                                    dict(outcome='completed-fail'), dict(exit_code=1)])
def test_worker_evidence_cannot_override_supervisor_failure(runner, tmp_path, changes):
    (tmp_path / 'completion.json').write_text('{"lane":"sqlite","status":"passed"}')
    assert runner._classify(completed(**changes), tmp_path, 'sqlite')[0] == 'failed'


def test_rejects_unexecuted_coroutine_and_non_none_result(runner):
    from integration.worker import _run

    async def unexecuted(ctx):
        raise AssertionError('must not run')

    for invalid in [unexecuted, lambda ctx: True, lambda ctx: iter(())]:
        with pytest.raises(TypeError, match='synchronously'):
            _run(invalid, None)
    assert _run(lambda ctx: None, None) is None


def test_missing_postgres_driver_blocks_before_cluster_setup(runner, tmp_path, monkeypatch):
    from integration import postgres
    from integration.support import Blocked, Context

    monkeypatch.setitem(sys.modules, 'psycopg2', None)
    monkeypatch.setattr(postgres, '_tool', lambda *a: pytest.fail('binary lookup before driver check'))
    with pytest.raises(Blocked, match='psycopg2-binary'):
        with postgres.cluster(Context(tmp_path, tmp_path, 'postgres', pg_bin=tmp_path)):
            pytest.fail('cluster started without driver')
    assert not list(tmp_path.iterdir())


def test_missing_http_dependency_is_blocked_before_server_setup(runner, tmp_path, monkeypatch):
    from integration import worker
    from integration.support import Blocked, Context

    monkeypatch.setitem(sys.modules, 'httpx', None)
    with pytest.raises(Blocked, match='httpx'):
        worker._dispatch(Context(tmp_path, tmp_path, 'sqlite'))
    assert not list(tmp_path.iterdir())


def _summary(directory):
    manifest, = directory.glob('*/integration.json')
    return json.loads(manifest.read_text(encoding='utf-8'))


_FACTS = {
    'recovery': dict(child_exit=73, tree_stopped=True, lease_blocked=True, original_sha256='a' * 64,
                     candidate_sha256='b' * 64, restored_sha256='a' * 64, mode_restored=True, rollback_verified=True),
    'operations': dict(backup_files=52, restore_verified=True, crash_exit=74, crash_log='server-000000000002.log',
                       crash_stopped=False, created_sha='e' * 40, branch_verified=True, pending_verified=True,
                       retry_calls=0, reconciled_rows=1, duplicate_status=409),
    'workload': dict(events=400, healthy=10, health_seconds=[0.125] * 10, max_health_seconds=0.125,
                     info_seconds=30, analysis_seconds=45, report_ids=['a' * 12, 'b' * 12], routing_verified=True),
}
_PRIVATE = 'synthetic-private-git-argument'
_SHUTDOWN = b'SELF-HEALING SYSTEM SHUTDOWN COMPLETE\n'


def _drill_fixture(runner, lane, root, directory):
    ctx = runner.drill.DrillContext(root, directory, lane)
    count = {'operations': 4, 'workload': 1, 'recovery': 0}[lane]
    for pid in range(1, count + 1):
        name = f'server-{pid:012x}.log'
        ctx.note(f'Started server pid={pid}, log={name}')
        exit_info = b'74 tree_stopped=1\n' if pid == 2 else b'0 tree_stopped=1\n' + _SHUTDOWN
        (directory / name).write_bytes(f'pid={pid} exit='.encode() + exit_info)
    with runner.drill.Drill(ctx) as drill:
        for stage in runner.drill.STAGES[lane][:-1]:
            drill.record(stage)
        drill.record('complete', **_FACTS[lane])
    (directory / 'completion.json').write_text(json.dumps({'lane': lane, 'status': 'passed'}))
    return ctx


@pytest.mark.parametrize('duration', [240, math.nextafter(240.0, math.inf), 241])
def test_enforce_worker_cap_including_start_and_finish(runner, tmp_path, monkeypatch, duration):
    def worker(command, cwd, timeout):
        assert timeout == 240
        directory = Path(command[-2])
        _drill_fixture(runner, 'recovery', Path(cwd), directory)
        return completed(duration_seconds=duration, output=_PRIVATE)

    monkeypatch.setattr(runner, 'run_tests', worker)
    assert runner.main(['recovery', '--artifacts', str(tmp_path)]) == int(duration > 240)
    report = _summary(tmp_path)
    step, = report['steps']
    status = 'failed' if duration > 240 else 'passed'
    assert step['status'] == report['status'] == status
    assert step['seconds'] == duration and step['tree_stopped'] and 'scratch' not in step
    log = Path(step['log']).read_text()
    assert f'result={status}' in log and _PRIVATE not in log


def test_unicode_evidence_path_with_redirected_console(runner, tmp_path, monkeypatch):
    path = tmp_path / 'test results 雪'
    buffer = io.BytesIO()
    stdout = io.TextIOWrapper(buffer, encoding='ascii')
    monkeypatch.setattr(sys, 'stdout', stdout)
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **kw: completed(outcome='completed-fail', exit_code=1))
    assert runner.main(['sqlite', '--artifacts', str(path)]) == 1
    assert str(path) in buffer.getvalue().decode('utf-8')
    assert str(path) in _summary(path)['steps'][0]['log']


def test_all_continues_after_failure_in_fresh_directories(runner, tmp_path, monkeypatch):
    scratch_paths = []

    def fake_worker(command, cwd, timeout):
        assert timeout == 240 and '-I' in command and '-B' in command
        scratch = Path(cwd)
        assert not list(scratch.iterdir()) and scratch not in scratch_paths
        scratch_paths.append(scratch)
        lane, directory, _ = command[-3:]
        record = Path(directory) / 'completion.json'
        assert not record.exists()
        if lane == 'sqlite':
            return completed(exit_code=1, outcome='completed-fail')
        if lane in _FACTS:
            _drill_fixture(runner, lane, scratch, Path(directory))
            return completed(output=_PRIVATE)
        record.write_text(json.dumps({'lane': lane, 'status': 'passed'}))
        return completed()

    monkeypatch.setattr(runner, 'run_tests', fake_worker)
    assert runner.main(['all', '--artifacts', str(tmp_path)]) == 1
    report = _summary(tmp_path)
    assert report['status'] == 'failed'
    assert 'code 1' in report['steps'][0]['error'] and 'worker.log' in report['steps'][0]['error']
    assert [s['lane'] for s in report['steps']] == list(runner.LANES)
    assert [s['status'] for s in report['steps']] == ['failed'] + ['passed'] * (len(runner.LANES) - 1)
    assert list(runner.LANES[-3:]) == list(_FACTS)
    assert all(Path(s['log']).read_text() == 'observed' for s in report['steps'][:-3])
    for step, count in zip(report['steps'][-3:], (0, 4, 1), strict=True):
        text = Path(step['log']).read_text()
        assert 'result=passed' in text and text.count('Started server pid=') == count and _PRIVATE not in text
    assert all(not p.exists() for p in scratch_paths)
    assert runner.main(['clients', '--artifacts', str(tmp_path)]) == 0
    assert len(list(tmp_path.glob('*/integration.json'))) == 2


@pytest.mark.parametrize('interrupted', [True, False])
def test_interrupt_or_uncertain_tree_stops_all(runner, tmp_path, monkeypatch, interrupted):
    def stop(*args, **kwargs):
        if interrupted:
            exc = KeyboardInterrupt()
            exc.test_run = completed(exit_code=130, outcome='interrupted')
            raise exc
        return completed(outcome='timeout', exit_code=124, tree_stopped=False)

    scratch = tmp_path / 'owned'
    scratch.mkdir()
    monkeypatch.setattr(runner.tempfile, 'mkdtemp', lambda **_: str(scratch))
    monkeypatch.setattr(runner, 'run_tests', stop)
    assert runner.main(['all', '--artifacts', str(tmp_path)]) == (130 if interrupted else 1)
    report = _summary(tmp_path)
    assert report['status'] == report['steps'][0]['status'] == ('interrupted' if interrupted else 'failed')
    assert all(s['status'] == 'pending' for s in report['steps'][1:])
    assert scratch.exists() == (not interrupted)
    if not interrupted:
        assert report['steps'][0]['scratch'] == str(scratch.resolve())


def test_missing_selected_binary_is_blocked(runner, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PYTHONOPTIMIZE', '2')
    monkeypatch.setenv('PYTHONPATH', str(tmp_path))
    (tmp_path / 'sitecustomize.py').write_text('raise SystemExit("inherited import")')
    assert runner.main(['postgres', '--pg-bin', 'absent', '--artifacts', 'evidence']) == 1
    report = _summary(tmp_path / 'evidence')
    assert report['status'] == 'failed'
    step, = report['steps']
    assert step['status'] == 'blocked' and step['exit_code'] == 2 and step['tree_stopped']
    assert '--pg-bin' in step['error']


@pytest.mark.parametrize('version', [(3, 11), (3, 14)])
def test_unsupported_python_blocks_before_scratch(runner, tmp_path, monkeypatch, version):
    monkeypatch.setattr(sys, 'version_info', version)
    monkeypatch.setattr(runner.tempfile, 'mkdtemp', lambda **kw: pytest.fail('allocated scratch'))
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **kw: pytest.fail('launched worker'))
    assert runner.main(['all', '--artifacts', str(tmp_path)]) == 1
    report = _summary(tmp_path)
    assert report['status'] == 'failed' and len(report['steps']) == len(runner.LANES)
    for step in report['steps']:
        assert step['status'] == 'blocked' and 'Python 3.12' in step['error']
        assert 'scratch' not in step and 'Python 3.12' in Path(step['log']).read_text()


def test_redis_multicall_executable_keeps_invocation_name(runner, tmp_path, monkeypatch):
    target = tmp_path / 'redis-check-rdb'
    target.touch()
    link = tmp_path / 'redis-server'
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f'File symlinks unavailable: {exc}')
    monkeypatch.chdir(tmp_path)

    def worker(command, *args, **kwargs):
        assert json.loads(command[-1])['redis_server'] == str(link)
        (Path(command[-2]) / 'completion.json').write_text('{"lane":"redis","status":"passed"}')
        return completed()

    monkeypatch.setattr(runner, 'run_tests', worker)
    assert runner.main(['redis', '--redis-server', link.name, '--artifacts', 'evidence']) == 0


@pytest.fixture
def controlled_server(runner, tmp_path, monkeypatch):
    from integration import serve

    monkeypatch.setattr(sys, 'path', sys.path.copy())
    monkeypatch.setitem(sys.modules, 'main', SimpleNamespace(app=object(), SERVER_LOOP='auto'))
    env = dict(GIT_ALLOW_PROTOCOL='file', AI_PROVIDER='mock', ENABLE_EMAIL_NOTIFICATIONS='false',
               PYTHON_DOTENV_DISABLED='1', AUTOCURE_DATA_ROOT=str(tmp_path.parent / 'app'))
    monkeypatch.setattr(serve, 'os', SimpleNamespace(environ=env))
    listener = Mock()
    listener.getsockname.return_value = ('127.0.0.1', 43210)
    monkeypatch.setattr(serve, 'socket', SimpleNamespace(socket=lambda: nullcontext(listener)))
    return serve, listener


@pytest.mark.parametrize('fault', [None, 'exception', 'not-started', 'early-exit', 'forced-exit', 'lifespan'])
def test_server_publishes_port_only_after_startup(controlled_server, tmp_path, monkeypatch, fault):
    serve, listener = controlled_server
    port, pending, stopped = tmp_path / 'port', tmp_path / 'port.tmp', tmp_path / 'stopped'

    async def startup(server, sockets):
        assert sockets == [listener]
        assert not port.exists() and not pending.exists()
        if fault == 'exception':
            raise OSError('Injected startup failure')
        server.started = fault != 'not-started'
        server.should_exit = fault == 'early-exit'
        server.force_exit = fault == 'forced-exit'
        server.lifespan = SimpleNamespace(should_exit=fault == 'lifespan')

    def run(server, sockets):
        listener.bind.assert_called_once_with(('127.0.0.1', 0))
        assert not port.exists() and not pending.exists()
        asyncio.run(server.startup(sockets=sockets))
        assert fault is None, 'Invalid startup returned normally'
        assert port.read_bytes() == b'43210'
        assert not pending.exists() and not stopped.exists()
        (tmp_path / 'stop').touch()

    monkeypatch.setattr(serve.uvicorn.Server, 'startup', startup)
    monkeypatch.setattr(serve.uvicorn.Server, 'run', run)
    if fault is None:
        serve.serve(tmp_path)
        assert stopped.exists()
    else:
        with pytest.raises(OSError if fault == 'exception' else RuntimeError):
            serve.serve(tmp_path)
        assert not port.exists() and not pending.exists() and not stopped.exists()


def test_server_cannot_record_forced_exit_as_graceful(controlled_server, tmp_path, monkeypatch):
    serve, _ = controlled_server

    def force_exit(server, sockets):
        assert server.config.timeout_graceful_shutdown is None
        server.started = server.force_exit = True
        server.lifespan = SimpleNamespace(should_exit=False)
        (tmp_path / 'stop').touch()

    monkeypatch.setattr(serve.uvicorn.Server, 'run', force_exit)
    with pytest.raises(RuntimeError, match='lifespan'):
        serve.serve(tmp_path)
    assert not (tmp_path / 'stopped').exists()


@pytest.mark.parametrize('interrupt', [True, False])
@pytest.mark.parametrize('fault', ['log', 'scratch', 'both'])
def test_cleanup_failures_are_recorded_without_masking_interrupt(
        runner, tmp_path, monkeypatch, interrupt, fault):
    scratch = tmp_path / 'owned'
    scratch.mkdir()
    monkeypatch.setattr(runner.tempfile, 'mkdtemp', lambda **kw: str(scratch))

    def worker(command, *args, **kwargs):
        if interrupt:
            exc = KeyboardInterrupt()
            exc.test_run = completed(exit_code=130, outcome='interrupted')
            raise exc
        (Path(command[-2]) / 'completion.json').write_text('{"lane":"sqlite","status":"passed"}')
        return completed()

    def fail(*args, **kwargs):
        raise OSError('injected failure')

    monkeypatch.setattr(runner, 'run_tests', worker)
    if fault in ('log', 'both'):
        write = Path.write_text
        monkeypatch.setattr(Path, 'write_text', lambda path, *a, **kw:
                            fail() if path.name == 'worker.log' else write(path, *a, **kw))
    if fault in ('scratch', 'both'):
        monkeypatch.setattr(runner.shutil, 'rmtree', fail)
    assert runner.main(['all' if interrupt else 'sqlite', '--artifacts', str(tmp_path)]) == (130 if interrupt else 1)
    report = _summary(tmp_path)
    step = report['steps'][0]
    assert report['status'] == step['status'] == ('interrupted' if interrupt else 'failed')
    assert all(other['status'] == 'pending' for other in report['steps'][1:])
    assert ('scratch' in step) == scratch.exists() == (fault != 'log')
    assert len(step['cleanup_errors']) == (2 if fault == 'both' else 1)
    assert all('injected failure' in error for error in step['cleanup_errors'])


def test_worker_uses_local_defaults_in_contaminated_environment(runner, tmp_path, monkeypatch):
    for key in ('GIT_DIR', 'GIT_CONFIG_COUNT', 'GITHUB_TOKEN', 'GROQ_API_KEY', 'HTTP_PROXY',
                'NODE_OPTIONS', 'PYTHONOPTIMIZE', 'DB_PASSWORD', 'REDIS_PASSWORD',
                'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS',
                'aUtOcUrE_ToKeN_KeY', 'Autocure_Token_Key_Previous',
                'AUTOCURE_MAX_REQUEST_BYTES', 'aUtOcUrE_MaX_ReQuEsT_ByTeS',
                'aUtOcUrE_WoRkErS'):
        monkeypatch.setenv(key, 'should-not-reach-worker')
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    code = f'''
import os, sys
sys.path[:0] = [{str(runner.ROOT)!r}, {str(runner.ROOT / 'src')!r}]
from integration import worker
def inspect_environment(ctx):
    assert __debug__ and 'should-not-reach-worker' not in os.environ.values()
    assert os.environ['GIT_ALLOW_PROTOCOL'] == 'file'
    assert os.environ['PYTHON_DOTENV_DISABLED'] == '1'
    assert os.environ['AI_PROVIDER'] == 'mock' and os.environ['DB_TYPE'] == 'sqlite'
    assert os.environ['ENABLE_EMAIL_NOTIFICATIONS'] == 'false'
    assert os.environ['GIT_PULL_INTERVAL'] == '0'
    assert not any(k.upper() == 'AUTOCURE_WORKERS' for k in os.environ)
    assert os.environ['REDIS_HOST'] == '127.0.0.1'
    assert os.environ['AUTOCURE_DATA_ROOT'] == str(ctx.root / 'app')
    assert os.environ['AUTOCURE_TOKEN_KEY'] == 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='
    assert os.environ['AUTOCURE_TOKEN_KEY_PREVIOUS'] == ''
worker._dispatch = inspect_environment
sys.exit(worker.main('sqlite', {str(tmp_path)!r}, '{{}}'))
'''
    result = runner.run_tests([sys.executable, '-I', '-B', '-c', code], str(scratch), timeout=30)
    assert runner._classify(result, tmp_path, 'sqlite') == ('passed', None), result


@pytest.mark.parametrize('lane,dependency', [('providers', 'aiohttp'), ('smtp', 'cryptography'),
                                             *((lane, 'jsonschema') for lane in (
                                                 'sqlite', 'postgres', 'redis', 'clients', 'browser',
                                                 'providers', 'smtp', *_FACTS))])
def test_missing_dependency_blocks_before_import(runner, tmp_path, monkeypatch, lane, dependency):
    from integration import worker
    from integration.support import Blocked, Context

    monkeypatch.setitem(sys.modules, dependency, None)
    with pytest.raises(Blocked, match=dependency):
        worker._dispatch(Context(tmp_path, tmp_path, lane))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('event,args', [
    ('socket.getaddrinfo', ('private.invalid',)),
    ('socket.gethostbyname', ('private.invalid',)),
    ('socket.gethostbyaddr', ('127.0.0.1',)),
    ('socket.getnameinfo', (('127.0.0.1', 1234),)),
    ('socket.connect', (SimpleNamespace(family=socket.AF_INET6), ('127.0.0.1', 1234))),
    ('socket.connect', (SimpleNamespace(family=socket.AF_INET), ('127.0.0.1', 1235))),
    ('socket.connect', (SimpleNamespace(family=socket.AF_INET), ('private.invalid', 1234))),
    ('socket.sendto', (None, ('private.invalid', 1234))),
])
def test_swallowed_peer_violation_still_fails(runner, monkeypatch, event, args):
    from integration.peers import restrict_to

    hooks = []  # Never attach an irreversible hook to the test process.
    monkeypatch.setattr(sys, 'addaudithook', hooks.append)
    with pytest.raises(AssertionError, match='restriction violated') as failure:
        with restrict_to(1234) as connections:
            audit, = hooks
            audit('socket.getaddrinfo', ('127.0.0.1', 1234, 0, 1, 0))
            audit('socket.connect', (SimpleNamespace(family=socket.AF_INET), ('127.0.0.1', 1234)))
            assert connections == [True]
            with pytest.raises(PermissionError) as denied:
                audit(event, args)
            assert 'private.invalid' not in str(denied.value)
    assert 'private.invalid' not in str(failure.value)


def test_hook_requires_observed_connections_and_closes_with_scenario(runner, monkeypatch):
    from integration.peers import restrict_to

    hooks = []
    monkeypatch.setattr(sys, 'addaudithook', hooks.append)
    with pytest.raises(AssertionError, match='No audited connection'):
        with restrict_to(1234):
            pass
    args = (SimpleNamespace(family=socket.AF_INET), ('127.0.0.1', 1234))
    with restrict_to(1234) as connections:
        hooks[-1]('socket.connect', args)
        hooks[-1]('socket.connect', args)
    assert connections == [True, True]
    with pytest.raises(PermissionError):
        hooks[-1]('socket.connect', args)


@pytest.mark.parametrize('case', ['client', 'server', 'wrong-port', 'external', 'address', 'datagram', 'closed'])
def test_sendmsg_only_on_connected_peer_stream(runner, monkeypatch, case):
    from integration.peers import restrict_to

    hooks = []
    monkeypatch.setattr(sys, 'addaudithook', hooks.append)
    endpoint = ('127.0.0.1', 1234)
    local, remote = ('127.0.0.1', 1235), endpoint
    if case == 'server':
        local, remote = remote, local
    if case == 'external':
        local = ('192.0.2.1', 1235)
    if case == 'wrong-port':
        remote = ('127.0.0.1', 1236)

    def peer():
        if case == 'closed':
            raise OSError('not connected')
        return remote

    sock = SimpleNamespace(family=socket.AF_INET, getsockname=lambda: local, getpeername=peer,
                           type=socket.SOCK_DGRAM if case == 'datagram' else socket.SOCK_STREAM)
    args = (sock, endpoint if case == 'address' else None)
    if case in ('client', 'server'):
        with restrict_to(1234) as connections:
            hooks[-1]('socket.connect', (sock, endpoint))
            hooks[-1]('socket.sendmsg', args)
            assert connections == [True]
        with pytest.raises(PermissionError):
            hooks[-1]('socket.sendmsg', args)
    else:
        with pytest.raises(AssertionError, match='restriction violated'), restrict_to(1234):
            with pytest.raises(PermissionError):
                hooks[-1]('socket.sendmsg', args)


@pytest.mark.parametrize('lane', ['providers', 'smtp'])
@pytest.mark.parametrize('fault', ['handler', 'cleanup', 'network'])
def test_peer_failure_leaves_only_sanitized_evidence(runner, tmp_path, monkeypatch, lane, fault):
    supervise = runner.run_tests

    def failing_scenario(command, cwd, timeout):
        code = f'''
import logging, socket, sys
sys.path[:0] = [{str(runner.ROOT)!r}, {str(runner.ROOT / 'src')!r}]
from integration import worker, peers
def scenario(ctx):
    logging.error('private.invalid')
    if {fault!r} == 'network':
        with peers.restrict_to(1234):
            try:
                sys.audit('socket.gethostbyname', 'private.invalid')
            except PermissionError:
                pass
    elif {fault!r} == 'cleanup':
        try:
            return
        finally:
            raise OSError('private.invalid')
    else:
        raise AssertionError('private.invalid')
worker._dispatch = scenario
sys.exit(worker.main(*sys.argv[1:]))
'''
        return supervise([sys.executable, '-I', '-B', '-c', code, *command[-3:]], cwd, timeout)

    monkeypatch.setattr(runner, 'run_tests', failing_scenario)
    assert runner.main([lane, '--artifacts', str(tmp_path)]) == 1
    step, = _summary(tmp_path)['steps']
    assert step['status'] == 'failed' and step['tree_stopped'] and step['exit_code'] == 1
    assert 'scratch' not in step and not list(tmp_path.rglob('completion.json'))
    error = 'OSError' if fault == 'cleanup' else 'AssertionError'
    assert Path(step['log']).read_text().strip() == f'[{lane}] Local peer check failed: {error}'


def test_provider_handler_errors_cannot_look_like_expected_rejections(runner):
    from integration.providers import _check_peer

    _check_peer([])
    with pytest.raises(AssertionError) as rejected:
        _check_peer([RuntimeError('private.invalid')])
    assert 'private.invalid' not in str(rejected.value)


@pytest.mark.parametrize('lane', _FACTS)
def test_drill_checkpoint_order_and_complete_facts(runner, tmp_path, lane):
    ctx = runner.drill.DrillContext(tmp_path, tmp_path, lane)
    stages = runner.drill.STAGES[lane]
    path = tmp_path / f'{lane}.json'
    with pytest.raises(ValueError), runner.drill.Drill(ctx) as drill:
        assert json.loads(path.read_text())['stages'] == [stages[0]]
        drill.record(stages[2])
    assert json.loads(path.read_text())['status'] == 'failed'
    with pytest.raises(ValueError), runner.drill.Drill(ctx) as drill:
        drill.record(stages[1])
        drill.record(stages[1])
        drill.record(stages[0])
    record = json.loads(path.read_text())
    assert record['stages'] == list(stages[:2]) and record['stage'] == stages[1]
    with pytest.raises(ValueError), runner.drill.Drill(ctx) as drill:
        for stage in stages:
            drill.record(stage)
    assert json.loads(path.read_text())['status'] == 'failed'
    with pytest.raises(ValueError), runner.drill.Drill(ctx) as drill:
        drill.record(stages[0], diagnostic=_PRIVATE)
    assert _PRIVATE not in path.read_text()


@pytest.mark.parametrize('lane,facts', [
    ('recovery', {'original_sha256': _PRIVATE}), ('recovery', {'child_exit': True}),
    ('operations', {'crash_log': '../server-000000000002.log'}), ('operations', {'created_sha': _PRIVATE}),
    ('workload', {'info_seconds': float('nan')}), ('workload', {'health_seconds': [float('inf')]}),
    ('workload', {'report_ids': [_PRIVATE]}), ('workload', {'analysis_seconds': -1}),
])
def test_invalid_observations_never_reach_checkpoints(runner, tmp_path, lane, facts):
    ctx = runner.drill.DrillContext(tmp_path, tmp_path, lane)
    with pytest.raises(ValueError), runner.drill.Drill(ctx) as drill:
        drill.record(runner.drill.STAGES[lane][0], **facts)
    data = json.loads((tmp_path / f'{lane}.json').read_text())
    assert data['status'] == 'failed' and data['facts'] == {}


@pytest.mark.parametrize('lane,stage,facts', [
    ('recovery', 'crash', dict(child_exit=73, tree_stopped=False)),
    ('operations', 'publish', dict(crash_log='server-000000000002.log', crash_exit=74, crash_stopped=False)),
    ('workload', 'info', dict(healthy=2, health_seconds=[0.1, 5.01], max_health_seconds=5.01, events=80)),
    ('workload', 'analysis', dict(analysis_seconds=45.1)),
])
def test_abort_retains_latest_safe_facts(runner, tmp_path, lane, stage, facts):
    ctx = runner.drill.DrillContext(tmp_path, tmp_path, lane)
    stages = runner.drill.STAGES[lane]
    with pytest.raises(TimeoutError), runner.drill.Drill(ctx) as drill:
        for milestone in stages[:stages.index(stage) + 1]:
            drill.record(milestone)
        drill.record(stage, **facts)
        raise TimeoutError(_PRIVATE)
    data = json.loads((tmp_path / f'{lane}.json').read_text())
    assert data['status'] == 'failed' and data['stage'] == stage and data['facts'] == facts
    assert _PRIVATE not in str(data) and 'complete' not in data['stages']


@pytest.mark.parametrize('lane', _FACTS)
def test_outer_gate_rechecks_every_fact_and_milestone(runner, tmp_path, lane):
    directory = tmp_path / lane
    directory.mkdir()
    _drill_fixture(runner, lane, tmp_path, directory)
    path = directory / f'{lane}.json'
    record = json.loads(path.read_text())

    def reject(**changes):
        path.write_text(json.dumps(record | changes))
        assert runner._classify(completed(), directory, lane, tmp_path)[0] == 'failed'

    assert runner._classify(completed(), directory, lane, tmp_path) == ('passed', None)
    for key in record['facts']:
        reject(facts={k: v for k, v in record['facts'].items() if k != key})
    for stage in record['stages']:
        reject(stages=[s for s in record['stages'] if s != stage])
    for key, value in [('seconds', False), ('seconds', 241), ('status', 'running'), ('stage', 'crash'),
                       ('limits', {'child_seconds': 20}), ('stages', record['stages'][::-1]), ('extra', 1)]:
        reject(**{key: value})
    for change in {
        'recovery': [dict(child_exit=0), dict(tree_stopped=1), dict(rollback_verified=False),
                     dict(restored_sha256='b' * 64), dict(candidate_sha256='a' * 64)],
        'operations': [dict(backup_files=0), dict(crash_stopped=0), dict(crash_exit=0), dict(retry_calls=1),
                       dict(reconciled_rows=2), dict(duplicate_status=200), dict(restore_verified=False)],
        'workload': [dict(events=399), dict(healthy=9), dict(info_seconds=30.01), dict(analysis_seconds=45.01),
                     dict(health_seconds=[5.1] * 10, max_health_seconds=5.1), dict(max_health_seconds=0.1),
                     dict(report_ids=['b' * 12] * 2), dict(routing_verified=1)],
    }[lane]:
        reject(facts=record['facts'] | change)


@pytest.mark.parametrize('fault', ['missing', 'unexpected', 'duplicate', 'mismatch', 'shutdown', 'wrong-crash',
                                   'extra-text', 'crlf', 'stopped', 'extra-log'])
def test_runner_reconciles_starts_with_exact_server_logs(runner, tmp_path, monkeypatch, fault):
    def worker(command, cwd, timeout):
        root, directory = Path(cwd), Path(command[-2])
        ctx = _drill_fixture(runner, 'operations', root, directory)
        normal, crash = sorted(directory.glob('server-*.log'))[:2]
        if fault == 'missing':
            normal.unlink()
        elif fault == 'unexpected':
            normal.write_bytes(b'pid=1 exit=74 tree_stopped=1\n')
        elif fault == 'duplicate':
            ctx.note(f'Started server pid=1, log={normal.name}')
        elif fault == 'mismatch':
            normal.write_bytes(normal.read_bytes().replace(b'pid=1', b'pid=2'))
        elif fault == 'shutdown':
            normal.write_bytes(normal.read_bytes().replace(_SHUTDOWN, b''))
        elif fault == 'wrong-crash':
            crash.write_bytes(crash.read_bytes() + _SHUTDOWN)
        elif fault == 'extra-text':
            normal.write_bytes(normal.read_bytes() + b'123\n')
        elif fault == 'crlf':
            normal.write_bytes(normal.read_bytes().replace(b'\n', b'\r\n'))
        elif fault == 'stopped':
            crash.write_bytes(crash.read_bytes().replace(b'stopped=1', b'stopped=0'))
        else:
            (directory / 'server-111111111111.log').write_bytes(normal.read_bytes())
        return completed()

    monkeypatch.setattr(runner, 'run_tests', worker)
    assert runner.main(['operations', '--artifacts', str(tmp_path)]) == 1
    step, = _summary(tmp_path)['steps']
    assert step['error'] == 'Drill evidence missing or invalid' and step['status'] == 'failed'
    assert 'scratch' not in step


def _no_private_text(capsys, artifacts):
    out, err = capsys.readouterr()
    assert _PRIVATE not in out + err
    for file in artifacts.rglob('*'):
        if file.is_file():
            assert _PRIVATE.encode() not in file.read_bytes()


@pytest.mark.parametrize('lane', [*_FACTS, 'all'])
def test_unwritable_manifest_does_not_expose_exception(runner, tmp_path, monkeypatch, capsys, lane):
    def fail(*args):
        raise PermissionError(_PRIVATE)

    monkeypatch.setattr(runner, '_write_report', fail)
    monkeypatch.setattr(runner, 'run_tests', lambda *a, **kw: pytest.fail('worker started without manifest'))
    assert runner.main([lane, '--artifacts', str(tmp_path)]) == 1
    _no_private_text(capsys, tmp_path)


@pytest.mark.parametrize('lane', _FACTS)
@pytest.mark.parametrize('fault', ['git-timeout', 'blocked', 'missing-milestones'])
def test_drill_worker_discards_private_streams(runner, tmp_path, monkeypatch, capsys, lane, fault):
    supervise = runner.run_tests

    def inject(command, cwd, timeout):
        program = f'''
import logging, subprocess, sys
sys.path[:0] = [{str(runner.ROOT)!r}, {str(runner.ROOT / 'src')!r}]
from integration import worker, drill
def scenario(ctx):
    private = {_PRIVATE!r}
    logging.error(private)
    assert logging.getLogger().isEnabledFor(logging.ERROR)
    print(private, file=sys.stderr)
    print(private)
    ctx.note(private)
    if {fault!r} == 'blocked':
        raise worker.Blocked(private)
    if {fault!r} == 'missing-milestones':
        return
    with drill.Drill(ctx):
        raise subprocess.TimeoutExpired(['git', private], 15)
worker._dispatch = scenario
sys.exit(worker.main(*sys.argv[1:]))
'''
        result = supervise([sys.executable, '-I', '-B', '-c', program, *command[-3:]], cwd, timeout)
        assert _PRIVATE in result.output
        return result

    monkeypatch.setattr(runner, 'run_tests', inject)
    assert runner.main([lane, '--artifacts', str(tmp_path)]) == 1
    step, = _summary(tmp_path)['steps']
    assert step['tree_stopped'] and 'scratch' not in step
    if fault == 'blocked':
        assert step['status'] == 'blocked' and step['exit_code'] == 2 and step['error'] == runner.drill.BLOCKED
    else:
        assert step['status'] == 'failed' and step['exit_code'] == 1
        assert not list(tmp_path.rglob('completion.json'))
        if fault == 'git-timeout':
            assert 'error=TimeoutExpired' in Path(step['log']).read_text()
            assert json.loads(next(tmp_path.rglob(lane + '.json')).read_text())['status'] == 'failed'
    _no_private_text(capsys, tmp_path)


@pytest.mark.parametrize('fault', ['supervisor', 'outcome', 'log', 'scratch', 'raised', 'blocked', 'completion',
                                   'evidence', 'interrupted', 'timeout', 'exit', 'unknown-error', 'success'])
def test_private_values_never_enter_drill_reports(runner, tmp_path, monkeypatch, capsys, fault):
    scratch, artifacts = tmp_path / 'scratch', tmp_path / 'evidence'
    scratch.mkdir()
    monkeypatch.setattr(runner.tempfile, 'mkdtemp', lambda **kw: str(scratch))

    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired(['git', _PRIVATE], 15)

    def worker(command, cwd, timeout):
        directory = Path(command[-2])
        if fault == 'raised':
            fail()
        if fault == 'unknown-error':
            raise type(_PRIVATE, (Exception,), {})(_PRIVATE)
        if fault == 'interrupted':
            exc = KeyboardInterrupt(_PRIVATE)
            exc.test_run = completed(exit_code=130, outcome='interrupted', output=_PRIVATE, error=_PRIVATE)
            raise exc
        ctx = _drill_fixture(runner, 'recovery', scratch, directory)
        ctx.note(f'Started server pid=42, log={_PRIVATE}')
        return completed(output=_PRIVATE, **{
            'supervisor': dict(error=_PRIVATE), 'outcome': dict(outcome=_PRIVATE),
            'timeout': dict(exit_code=124, outcome='timeout'), 'exit': dict(exit_code=_PRIVATE),
            'blocked': dict(exit_code=2, outcome='completed-fail'),
        }.get(fault, {}))

    if fault == 'scratch':
        monkeypatch.setattr(runner.shutil, 'rmtree', fail)
    if fault == 'log':
        write = Path.write_text
        monkeypatch.setattr(Path, 'write_text', lambda path, *a, **kw:
                            fail() if path.name == 'worker.log' else write(path, *a, **kw))
    if fault in ('blocked', 'completion', 'evidence'):
        read = Path.read_text

        def inject(path, *args, **kwargs):
            if path.name == 'completion.json' and fault == 'blocked':
                return json.dumps(dict(lane='recovery', status='blocked', error=_PRIVATE))
            if path.name == ('recovery.json' if fault == 'evidence' else 'completion.json'):
                raise ValueError(_PRIVATE)
            return read(path, *args, **kwargs)

        monkeypatch.setattr(Path, 'read_text', inject)
    monkeypatch.setattr(runner, 'run_tests', worker)
    assert runner.main(['recovery', '--artifacts', str(artifacts)]) == {'interrupted': 130, 'success': 0}.get(fault, 1)
    step, = _summary(artifacts)['steps']
    assert step['status'] == {'interrupted': 'interrupted', 'success': 'passed'}.get(fault, 'failed')
    assert ('scratch' in step) == scratch.exists() == (fault in ('raised', 'unknown-error', 'scratch'))
    _no_private_text(capsys, artifacts)
