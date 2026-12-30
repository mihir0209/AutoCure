"""Offline regressions for the private Docker verifier. No daemon needed."""

import json
import os
from pathlib import Path
import signal
import sys
from unittest.mock import Mock

import pytest

from healing.test_runner import TestRun


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scripts import verify_containers
    return verify_containers


@pytest.fixture
def project(runner, tmp_path):
    scratch = tmp_path / 'private'
    scratch.mkdir()
    report = dict(steps=[], cycles=[], project='acverify' + 'a' * 32, scratch=str(scratch))
    instance = runner.Project(scratch, tmp_path, report)
    instance.work.mkdir()
    return instance


def test_missing_runtime_blocked(runner, monkeypatch, tmp_path):
    monkeypatch.setattr(runner.shutil, 'which', lambda *a, **k: None)
    calls = Mock(side_effect=AssertionError('CLI should not start'))
    monkeypatch.setattr(runner, 'run_tests', calls)
    assert runner.main(['--artifacts', str(tmp_path)]) == 2
    report = json.loads(next(tmp_path.rglob('containers.json')).read_text())
    assert report['status'] == 'blocked' and 'scratch' not in report
    assert report['steps'] == []
    calls.assert_not_called()


@pytest.mark.parametrize('exception,status,code', [(KeyboardInterrupt, 'interrupted', 130),
                                                    (RuntimeError, 'failed', 1)])
def test_run_cannot_report_success_after_failure(runner, monkeypatch, tmp_path, exception, status, code):
    def interrupt(self):
        raise exception('private details')

    monkeypatch.setattr(runner.Project, 'prepare', lambda self: None)
    monkeypatch.setattr(runner.Project, 'exercise', interrupt)
    assert runner.main(['--artifacts', str(tmp_path)]) == code
    text = next(tmp_path.rglob('containers.json')).read_text()
    report = json.loads(text)
    assert report['status'] == status and report['cleanup']['status'] == 'passed'
    assert 'scratch' not in report and 'private details' not in text


@pytest.mark.parametrize('output', ['Docker CLI error', 'Timed out waiting for Redis',
                                    'SYSTEM v2.0 - STARTING\nTimed out waiting for PostgreSQL'])
def test_expected_failure_requires_specific_evidence(project, runner, monkeypatch, output):
    monkeypatch.setattr(project, 'command', Mock(return_value=output))
    with pytest.raises(runner.Failed, match='wrong readiness'):
        project.negative('badpg', 'PostgreSQL', 'DB_PASSWORD=wrong')


@pytest.mark.parametrize('code', [None, -9, -15, 137, 143])
def test_mutating_interrupt_retains_daemon_recovery_info(project, runner, monkeypatch, code):
    project.owned = True
    if code is None:
        exc = KeyboardInterrupt()
        exc.tree_stopped = True
        supervisor = Mock(side_effect=exc)
    else:
        supervisor = Mock(return_value=TestRun(code, '', 1, 'completed-fail', True))
    monkeypatch.setattr(runner, 'run_tests', supervisor)
    with pytest.raises(KeyboardInterrupt if code is None else runner.Failed):
        project.command('build', ['stub'], mutating=True)
    assert project.tree_stopped and project.uncertain
    commands = Mock()
    monkeypatch.setattr(project, 'command', commands)
    monkeypatch.setattr(project, 'remove_oneoffs', lambda: None)
    monkeypatch.setattr(project, 'check_absent', lambda: None)
    monkeypatch.setattr(project, 'reclaim', lambda: None)
    with pytest.raises(runner.Failed):
        project.cleanup()
    assert 'down' in [call.args[0] for call in commands.call_args_list]
    assert 'inspect daemon for interrupted work' in project.report['cleanup']['errors']
    assert project.scratch.is_dir()


@pytest.mark.parametrize('kind,suffix,labeled', [
    ('containers', '-owner', False), ('containers', '-badpg', False), ('containers', '-waiting', False),
    ('containers', '-autocure-1', False), ('images', '-autocure:latest', False),
    ('volumes', '_postgres_data', False), ('networks', '_default', False),
    ('volumes', '-unknown', True), ('networks', '-unknown', True), ('containers', '-unknown', True),
])
def test_collision_never_runs_destructive_cleanup(project, runner, monkeypatch, kind, suffix, labeled):
    def names(resource, **options):
        if kind == resource and options.get('labeled', False) == labeled:
            return {project.name + suffix}
        return set()

    monkeypatch.setattr(project, 'names', names)
    command = Mock()
    monkeypatch.setattr(project, 'command', command)
    with pytest.raises(runner.Failed, match='already present'):
        project.check_absent()
    project.cleanup()
    assert not project.scratch.exists()
    command.assert_not_called()


def test_stage_only_tracked_runtime_files(project, runner, tmp_path):
    source = (tmp_path / 'source').resolve()
    paths = runner.REQUIRED | {'src/healing/transaction.py', 'src/services/a.py'}
    excluded = {'.env', 'data/auth.db', 'src/.env', 'src/websocket_client/client.test.js', 'logs/error.log'}
    for name in paths | excluded | {'src/untracked.py'}:
        path = source / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(name)
    index = ''.join(f'100644 ignored 0\t{name}\0' for name in paths | excluded)
    runner.stage(source, project.work, index)
    assert {p.relative_to(project.work).as_posix() for p in project.work.rglob('*') if p.is_file()} == (
        paths - {runner.PROBE})
    assert (project.scratch / 'probe.py').read_text() == runner.PROBE


@pytest.mark.parametrize('mode', ['missing', '120000', '100644'])
def test_stage_fails_on_missing_symlink_or_hardlink(project, runner, tmp_path, mode):
    source = tmp_path.resolve()
    (source / 'Dockerfile').write_text('build input')
    if mode == '100644':
        (source / 'alias').hardlink_to(source / 'Dockerfile')
    index = f'{mode} ignored 0\tDockerfile\0' if mode != 'missing' else '100644 ignored 0\t.env\0'
    with pytest.raises(runner.Failed):
        runner.stage(source, project.work, index)


@pytest.mark.parametrize('host,port,extra', [('0.0.0.0', '9292', False), ('::1', '9292', False),
                                              ('127.0.0.1', '0', False), ('127.0.0.1', '49152', True)])
def test_only_one_loopback_mapping(runner, host, port, extra):
    mapping = [{'HostIp': host, 'HostPort': port}]
    with pytest.raises(runner.Failed):
        runner.check_port({'9292/tcp': mapping, '5432/tcp': mapping if extra else None})
    assert runner.check_port({'9292/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '49152'}]}) == 49152


def test_host_http_refuses_redirects(runner, monkeypatch):
    connection = Mock()
    connection.getresponse.return_value.status = 302
    constructor = Mock(return_value=connection)
    monkeypatch.setattr(runner.http.client, 'HTTPConnection', constructor)
    with pytest.raises(runner.Failed):
        runner.check_http(43211)
    constructor.assert_called_once_with('127.0.0.1', 43211, timeout=5)
    connection.request.assert_called_once_with('GET', '/health')
    connection.close.assert_called_once()


@pytest.mark.parametrize('mismatch', ['project', 'network', 'volume', 'bind', 'health', 'restart', None])
def test_snapshot_requires_owned_healthy_stack(project, runner, monkeypatch, mismatch):
    def container(name):
        return {'Id': name, 'Image': f'image-{name}', 'RestartCount': 0,
                'Config': {'Labels': {runner.PROJECT_LABEL: project.name, 'com.docker.compose.service': name}},
                'State': {'Running': True, 'OOMKilled': False, 'Health': {'Status': 'healthy'}},
                'Mounts': [], 'NetworkSettings': {'Ports': {}}}

    app, pg, cache = map(container, runner.SERVICES)
    app['NetworkSettings']['Ports'] = {'9292/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '43921'}]}
    for name in runner.BINDS:
        app['Mounts'].append(dict(Type='bind', Destination='/app/' + name,
                                  Source=str(project.work / name), RW=True))
    app['Mounts'].append(dict(Type='tmpfs', Destination='/tmp', Source='', RW=True))
    pg['Mounts'] = [dict(Type='volume', Name=project.name + '_postgres_data', RW=True,
                         Destination='/var/lib/postgresql/data'),
                    dict(Type='bind', Destination='/docker-entrypoint-initdb.d/01-schema.sql', RW=False,
                         Source=str(project.work / 'src/database/schema.sql'))]
    cache['Mounts'] = [dict(Type='volume', Name=project.name + '_redis_data', RW=True, Destination='/data')]
    if mismatch == 'project':
        pg['Config']['Labels'][runner.PROJECT_LABEL] = 'another'
    elif mismatch == 'network':
        cache['NetworkSettings']['Ports']['6379/tcp'] = [{'HostIp': '0.0.0.0', 'HostPort': '6379'}]
    elif mismatch == 'volume':
        cache['Mounts'][0]['Name'] = 'external'
    elif mismatch == 'bind':
        app['Mounts'][0]['Source'] = '/user/data'
    elif mismatch == 'health':
        app['State']['Health']['Status'] = 'starting'
    elif mismatch == 'restart':
        pg['RestartCount'] = 1
    monkeypatch.setattr(project, 'command', Mock(return_value='\n'.join(runner.SERVICES)))
    monkeypatch.setattr(project, 'inspect', Mock(return_value=[app, pg, cache]))
    monkeypatch.setattr(runner, 'check_http', Mock())
    if mismatch:
        with pytest.raises(runner.Failed):
            project.snapshot()
    else:
        assert project.snapshot()['host_port'] == 43921


@pytest.mark.parametrize('code,oom,shutdown', [(0, True, True), (1, False, True), (137, False, True),
                                              (143, False, False), (0, False, False)])
def test_requires_clean_exit_and_shutdown_log(runner, code, oom, shutdown):
    with pytest.raises(runner.Failed):
        runner.check_shutdown({'ExitCode': code, 'Status': 'exited', 'OOMKilled': oom},
                              'SELF-HEALING SYSTEM SHUTDOWN COMPLETE' if shutdown else '')


@pytest.mark.parametrize('change', [{'mode': 'seed'}, {'report_id': 'f' * 12}, {'report_id': ''},
                                    {'html_sha256': 'b' * 64}, {'other': 'extra'}])
def test_no_stale_partial_or_wrong_proof(runner, change):
    seed = dict(mode='seed', report_id='d' * 12, html_sha256='e' * 64)
    restored = {**seed, 'mode': 'restore'}
    assert runner.check_probe(json.dumps(restored), 'restore', seed) == restored
    with pytest.raises(runner.Failed):
        runner.check_probe(json.dumps(restored | change), 'restore', seed)


def test_redacted_logs_ignore_inherited_environment(project, runner, monkeypatch):
    monkeypatch.setenv('DOCKER_HOST', 'tcp://unexpected')
    monkeypatch.setenv('COMPOSE_FILE', 'other.yaml')
    output = 'DB_PASSWORD=' + project.password + '\n' + project.password + '\naccess_token: sensitive'
    mock = Mock(return_value=TestRun(0, output, 0.5, 'completed-pass', True))
    monkeypatch.setattr(runner, 'run_tests', mock)
    project.command('log', ['/usr/bin/docker', 'logs'], log=True)
    text = next(project.artifacts.glob('*.log')).read_text()
    assert 'sensitive' not in text and '[redacted]' in text
    assert all(part not in text for part in project.password.split())
    argv = mock.call_args.args[0]
    assert 'tcp://unexpected' not in argv and 'other.yaml' not in argv
    assert 'os.execve' in argv[4] and runner.BIN in argv


@pytest.mark.parametrize('interrupt', [False, True])
def test_uncertain_cli_forbids_teardown(project, runner, monkeypatch, interrupt):
    project.owned = True
    supervisor = Mock(return_value=TestRun(0, '', 1, 'completed-pass', False))
    if interrupt:
        supervisor.side_effect = KeyboardInterrupt()
    monkeypatch.setattr(runner, 'run_tests', supervisor)
    with pytest.raises(KeyboardInterrupt if interrupt else runner.Failed):
        project.command('launch', ['stub'], mutating=True)
    with pytest.raises(runner.Failed):
        project.cleanup()
    assert project.scratch.is_dir() and 'scratch' in project.report
    assert supervisor.call_count == 1


@pytest.mark.parametrize('failure', ['logs', 'ownership', 'down', 'absence', 'interrupt', None])
def test_attempt_owned_teardown_and_retain_if_uncertain(project, runner, monkeypatch, failure):
    project.owned = True
    observed = []

    def step(label, *_args, **_kwargs):
        observed.append(label)
        if label == 'final-logs' and failure == 'interrupt':
            raise KeyboardInterrupt
        if failure == label.removeprefix('final-'):
            raise runner.Failed('expected failure')

    monkeypatch.setattr(project, 'command', step)
    monkeypatch.setattr(project, 'remove_oneoffs', lambda: step('oneoffs'))
    monkeypatch.setattr(project, 'check_absent', lambda: step('absence'))
    monkeypatch.setattr(project, 'reclaim', lambda: step('ownership'))
    if failure:
        with pytest.raises(KeyboardInterrupt if failure == 'interrupt' else runner.Failed):
            project.cleanup()
    else:
        project.cleanup()
    assert observed[-2:] == ['down', 'absence']
    assert project.scratch.exists() == bool(failure)
    assert project.report['cleanup']['status'] == ('failed' if failure else 'passed')


def test_oneoff_requires_exact_label(project, runner, monkeypatch):
    monkeypatch.setattr(project, 'names', lambda _: {project.name + '-owner'})
    monkeypatch.setattr(project, 'inspect', lambda _: [{'Config': {'Labels': {'autocure.owner': 'other'}}}])
    command = Mock()
    monkeypatch.setattr(project, 'command', command)
    with pytest.raises(runner.Failed):
        project.remove_oneoffs()
    command.assert_not_called()


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux Docker CLI supervisor')
def test_exiting_cli_cannot_leave_a_detached_plugin(project):
    stub = ('import subprocess,sys; '
            'p=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],start_new_session=True); '
            'print(p.pid, flush=True)')
    pid = int(project.command('stub', [sys.executable, '-I', '-c', stub], timeout=10))
    assert project.tree_stopped and not Path(f'/proc/{pid}').exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux Docker CLI supervisor')
def test_sigterm_stops_owned_cli_and_plugin(runner, tmp_path, monkeypatch):
    monkeypatch.setattr(runner.tempfile, 'tempdir', str(tmp_path))
    pids = tmp_path / 'pids'
    stub = '''
import os, signal, subprocess, sys, time
from pathlib import Path
plugin = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'], start_new_session=True)
Path(sys.argv[1]).write_text(f'{os.getpid()} {plugin.pid}')
os.kill(int(sys.argv[2]), signal.SIGTERM)
time.sleep(30)
'''
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    teardown = []

    def prepare(self):
        self.work.mkdir()
        self.owned = True
        self.compose = ['/bin/true']

    def exercise(self):
        self.command('build', [sys.executable, '-I', '-c', stub, str(pids), str(os.getpid())],
                     timeout=12, mutating=True)

    def reclaim(self):
        os.kill(os.getpid(), signal.SIGINT)
        teardown.append('reclaimed')

    monkeypatch.setattr(runner.Project, 'prepare', prepare)
    monkeypatch.setattr(runner.Project, 'exercise', exercise)
    monkeypatch.setattr(runner.Project, 'remove_oneoffs', lambda self: None)
    monkeypatch.setattr(runner.Project, 'reclaim', reclaim)
    monkeypatch.setattr(runner.Project, 'check_absent', lambda self: teardown.append('absent'))
    assert runner.main(['--artifacts', str(tmp_path)]) == 130
    report = json.loads(next(tmp_path.rglob('containers.json')).read_text())
    assert report['status'] == 'interrupted' and report['steps'][0]['outcome'] == 'interrupted'
    assert all(s['tree_stopped'] for s in report['steps'])
    scratch = Path(report['scratch'])
    assert teardown == ['reclaimed', 'absent'] and scratch.parent == tmp_path.resolve()
    assert report['cleanup']['errors'] == ['inspect daemon for interrupted work'] and scratch.is_dir()
    assert all(signal.getsignal(sig) == handler for sig, handler in previous.items())
    assert not any(Path('/proc', pid).exists() for pid in pids.read_text().split())


@pytest.mark.parametrize('fault', ['label', 'not waiting', 'killed', 'restarted', 'started', None])
def test_waiting_container_requires_exact_proof(project, runner, monkeypatch, fault):
    labels = {runner.PROJECT_LABEL: 'other' if fault == 'label' else project.name,
              'com.docker.compose.service': 'autocure'}
    inspected = [{'Id': 'cid', 'Config': {'Labels': labels}, 'State': {'Running': True}}]
    stopped = [{'RestartCount': int(fault == 'restarted'),
                'State': {'Status': 'exited', 'ExitCode': 137 if fault == 'killed' else 143, 'OOMKilled': False}}]
    commands = []

    def command(label, args, **kwargs):
        commands.append(label)
        if label in ('waiting-stop', 'waiting-remove'):
            assert args[-1] == 'cid'
        if fault == 'not waiting':
            return ''
        return 'Waiting for PostgreSQL\n' + ('SYSTEM v2.0 - STARTING' if fault == 'started' else '')

    monkeypatch.setattr(project, 'command', command)
    monkeypatch.setattr(project, 'inspect', Mock(side_effect=[inspected, stopped]))
    monkeypatch.setattr(runner.time, 'sleep', lambda _: None)
    if fault:
        with pytest.raises(runner.Failed):
            project.stop_waiting()
        assert 'waiting-remove' not in commands
        assert ('waiting-stop' in commands) == (fault not in ('label', 'not waiting'))
    else:
        project.stop_waiting()
        assert commands[-1] == 'waiting-remove' and project.report['readiness_stop']['exit_code'] == 143
