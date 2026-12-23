"""Offline tests of the integration gate. Never launch a real application or DB."""

import io
import json
from pathlib import Path
import socket
import sys
from types import SimpleNamespace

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
        record.write_text(json.dumps({'lane': lane, 'status': 'passed'}))
        return completed()

    monkeypatch.setattr(runner, 'run_tests', fake_worker)
    assert runner.main(['all', '--artifacts', str(tmp_path)]) == 1
    report = _summary(tmp_path)
    assert report['status'] == 'failed'
    assert 'code 1' in report['steps'][0]['error'] and 'worker.log' in report['steps'][0]['error']
    assert [s['lane'] for s in report['steps']] == list(runner.LANES)
    assert [s['status'] for s in report['steps']] == ['failed'] + ['passed'] * (len(runner.LANES) - 1)
    assert all(Path(s['log']).read_text() == 'observed' for s in report['steps'])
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


def test_server_cannot_record_forced_exit_as_graceful(runner, tmp_path, monkeypatch):
    from integration import serve

    monkeypatch.setattr(sys, 'path', sys.path.copy())
    monkeypatch.setitem(sys.modules, 'main', SimpleNamespace(app=object(), SERVER_LOOP='auto'))
    for key, value in dict(GIT_ALLOW_PROTOCOL='file', AI_PROVIDER='mock', ENABLE_EMAIL_NOTIFICATIONS='false',
                           PYTHON_DOTENV_DISABLED='1', AUTOCURE_DATA_ROOT=str(tmp_path.parent / 'app')).items():
        monkeypatch.setenv(key, value)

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
                'NODE_OPTIONS', 'PYTHONOPTIMIZE', 'DB_PASSWORD', 'REDIS_PASSWORD'):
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
    assert os.environ['REDIS_HOST'] == '127.0.0.1'
    assert os.environ['AUTOCURE_DATA_ROOT'] == str(ctx.root / 'app')
worker._dispatch = inspect_environment
sys.exit(worker.main('sqlite', {str(tmp_path)!r}, '{{}}'))
'''
    result = runner.run_tests([sys.executable, '-I', '-B', '-c', code], str(scratch), timeout=30)
    assert runner._classify(result, tmp_path, 'sqlite') == ('passed', None), result


@pytest.mark.parametrize('lane,dependency', [('providers', 'aiohttp'), ('smtp', 'cryptography'),
                                             *((lane, 'jsonschema') for lane in (
                                                 'sqlite', 'postgres', 'redis', 'clients', 'browser',
                                                 'providers', 'smtp'))])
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
