"""Focused verification-runner tests; never launch the repository test suite."""

import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('verification_runner', ROOT / 'scripts/verify.py')
verify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify)
REAL_RUN = subprocess.run
HEALING_FILES = [
    'tests/test_healing_engine.py',
    'tests/test_ast_patcher_rigor.py',
    'tests/test_transaction.py',
    'tests/test_transaction_cli.py',
    'tests/test_regression_guard.py',
    'tests/test_cascading_patcher.py',
]


@pytest.fixture
def execution(tmp_path, monkeypatch):
    root = tmp_path / 'repository space 雪'
    root.mkdir()
    monkeypatch.setattr(verify, 'ROOT', root)
    monkeypatch.setattr(verify, '_installed_packages', lambda: {'pytest': '9.2.0'})
    monkeypatch.setattr(verify.platform, 'platform', lambda: 'test-platform')
    monkeypatch.setattr(verify.platform, 'python_version', lambda: '3.12.test')
    tools = {name: str(root / 'tools space' / name) for name in ('node', 'npm', 'npm.cmd')}
    monkeypatch.setattr(verify.shutil, 'which', tools.get)
    execution = SimpleNamespace(root=root, calls=[], results=[], tools=tools)

    def run(command, **kwargs):
        log = Path(kwargs['stdout'].name)
        snapshot = json.loads((log.parent / 'verification.json').read_text(encoding='utf-8'))
        index = len(execution.calls)
        execution.calls.append(dict(command=command, kwargs=kwargs, snapshot=snapshot))
        outcome = execution.results[index] if index < len(execution.results) else 0
        if isinstance(outcome, BaseException):
            raise outcome
        kwargs['stdout'].write('mock output 雪 café\n'.encode('utf-8'))
        return SimpleNamespace(returncode=outcome)

    monkeypatch.setattr(verify.subprocess, 'run', run)
    return execution


def reports(base):
    return sorted(base.glob('*/verification.json'))


def read_report(path):
    return json.loads(path.read_text(encoding='utf-8'))


def expected_commands(suite, run_dir, tools):
    commands = []
    if suite in ('all', 'python', 'healing'):
        commands.append([sys.executable, '-m', 'pip', 'check'])
        if suite != 'healing':
            commands.append([sys.executable, 'quickstart.py', '--check'])
        lane = 'healing' if suite == 'healing' else 'python'
        commands.append([
            sys.executable, '-B', '-m', 'pytest', '-q', '--tb=short', '--show-capture=no',
            '-p', 'no:cacheprovider', '-p', 'pytest_asyncio.plugin',
            f'--junitxml={run_dir / (lane + ".xml")}',
        ] + (HEALING_FILES if suite == 'healing' else []))
    if suite in ('all', 'node'):
        npm = tools['npm.cmd' if sys.platform == 'win32' else 'npm']
        commands.extend(([tools['node'], '--version'], [npm, '--version'],
                         [npm, '--node-options=', 'test']))
    return commands


@pytest.mark.parametrize('suite', ['all', 'python', 'healing', 'node'])
def test_suites_commands_schema_and_streamed_logs(execution, suite, capsys):
    assert verify.main(['--suite', suite]) == 0
    path, = reports(execution.root / 'test-results/verification')
    report = read_report(path)
    assert set(report) == {
        'schema_version', 'suite', 'run_id', 'started_at', 'finished_at', 'platform',
        'python_executable', 'python_version', 'packages', 'status', 'error', 'steps',
    }
    assert report['schema_version'] == 1
    assert report['suite'] == suite
    assert report['run_id'] == path.parent.name
    assert report['platform'] == 'test-platform'
    assert report['python_executable'] == sys.executable
    assert report['python_version'] == '3.12.test'
    assert report['packages'] == {'pytest': '9.2.0'}
    assert report['status'] == 'passed' and report['error'] is None
    started, finished = (datetime.fromisoformat(report[key])
                         for key in ('started_at', 'finished_at'))
    assert started.utcoffset() == finished.utcoffset() == timedelta(0)
    assert finished >= started
    expected = expected_commands(suite, path.parent, execution.tools)
    assert [call['command'] for call in execution.calls] == expected
    assert [step['command'] for step in report['steps']] == expected
    for index, (step, call) in enumerate(zip(report['steps'], execution.calls), 1):
        assert set(step) == {'name', 'command', 'log_path', 'status', 'exit_code', 'error'}
        assert (step['status'], step['exit_code'], step['error']) == ('passed', 0, None)
        log = Path(step['log_path'])
        assert log.is_absolute() and log.parent == path.parent
        assert log.name == f'{index:02d}-{step["name"]}.log'
        assert 'mock output 雪 café' in log.read_text(encoding='utf-8')
        assert call['kwargs'] == dict(
            cwd=execution.root, env=call['kwargs']['env'], stdout=call['kwargs']['stdout'],
            stderr=subprocess.STDOUT, shell=False, check=False,
        )
        assert call['kwargs']['stdout'].closed
        assert all(isinstance(arg, str) for arg in call['command'])
        assert not any(arg in ('install', 'ci') for arg in call['command'])
        snapshot = call['snapshot']
        assert snapshot['status'] == 'running' and snapshot['finished_at'] is None
        assert snapshot['steps'][index - 1]['status'] == 'running'
        assert snapshot['steps'][index - 1]['exit_code'] is None
        assert all(step['status'] == 'passed' for step in snapshot['steps'][:index - 1])
        assert all(step['status'] == 'pending' for step in snapshot['steps'][index:])
    console = capsys.readouterr().out
    assert str(path.parent) in console and str(path) in console
    assert all(step['name'] in console and step['log_path'] in console for step in report['steps'])


def test_default_suite_and_every_atomic_transition(execution, monkeypatch):
    snapshots = []
    write = verify._write_report

    def record(path, report):
        snapshots.append(json.loads(json.dumps(report)))
        write(path, report)

    monkeypatch.setattr(verify, '_write_report', record)
    assert verify.main([]) == 0
    assert snapshots[0]['suite'] == 'all'
    assert snapshots[0]['status'] == 'running' and snapshots[0]['finished_at'] is None
    assert all((step['status'], step['exit_code'], step['error']) == ('pending', None, None)
               for step in snapshots[0]['steps'])
    assert len(snapshots) == 2 * len(execution.calls) + 2
    for index in range(len(execution.calls)):
        assert snapshots[2 * index + 1]['steps'][index]['status'] == 'running'
        assert snapshots[2 * index + 2]['steps'][index]['status'] == 'passed'
    assert snapshots[-1]['status'] == 'passed' and snapshots[-1]['finished_at'] is not None


def test_environment_contamination_is_removed_without_leaking_secrets(execution, monkeypatch, capsys):
    mixed_secret = 'mixed-bootstrap-secret-sentinel'
    inherited = {
        'AUTOCURE_DATA_ROOT': 'untrusted-data', 'DB_TYPE': 'postgres', 'AI_PROVIDER': 'real',
        'AUTOCURE_PROFILE': 'production', 'AUTOCURE_BIND_NON_LOOPBACK': '1',
        'AUTOCURE_TRUSTED_LOCAL_CONTAINER': '1', 'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME': 'bad',
        'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD': 'bootstrap-secret-sentinel',
        'aUtOcUrE_PrOfIlE': 'production', 'Autocure_Bind_Non_Loopback': '1',
        'aUtOcUrE_TrUsTeD_LoCaL_CoNtAiNeR': '1',
        'AUTOCURE_bootstrap_admin_username': 'bad', 'AuToCuRe_BoOtStRaP_AdMiN_PaSsWoRd': mixed_secret,
        'CORS_ORIGINS': 'https://evil.example', 'cOrS_oRiGiNs': 'https://evil.example',
        'AUTOCURE_COOKIE_SECURE': '0', 'aUtOcUrE_CoOkIe_SeCuRe': '0',
        'AUTOCURE_TOKEN_KEY': 'token-key-sentinel', 'aUtOcUrE_ToKeN_KeY': 'token-key-sentinel',
        'Autocure_Token_Key_Previous': 'prev-token-key-sentinel',
        'AUTOCURE_MAX_REQUEST_BYTES': '999999999', 'aUtOcUrE_MaX_UpLoAd_ByTeS': '999999999',
        'Autocure_Max_Zip_Entries': '1', 'aUtOcUrE_MaX_LoG_MeSsAgE_ByTeS': '1',
        'AuToCuRe_WoRkErS': '8',
        'ENABLE_EMAIL_NOTIFICATIONS': 'true', 'GIT_PULL_INTERVAL': '25',
        'PYTHON_DOTENV_DISABLED': '0', 'PYTHONDONTWRITEBYTECODE': '0',
        'GITHUB_TOKEN': 'secret-token-sentinel', 'GITHUB_WEBHOOK_SECRET': 'secret-hook-sentinel',
        'SERVER_HOST': 'public.example', 'SERVER_PORT': '4',
        'PYTEST_ADDOPTS': '--collect-only', 'PYTEST_PLUGINS': 'untrusted_plugin',
        'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '0', 'PYTEST_OTHER_SETTING': 'untrusted',
        'pYtEsT_mixed': 'untrusted', 'HTTP_PROXY': 'http://untrusted',
        'hTtPs_PrOxY': 'http://untrusted', 'ALL_proxy': 'socks://untrusted',
        'Ws_Proxy': 'http://untrusted', 'wSS_prOXy': 'http://untrusted',
        'NO_PROXY': 'untrusted', 'no_proxy': 'untrusted', 'FTP_PROXY': 'http://untrusted',
        'PYTHONUTF8': '0', 'PYTHONIOENCODING': 'ascii', 'KEEP_THIS': 'preserved',
        'NoDe_OpTiOnS': '--test-name-pattern=does-not-match-any-test',
        'NPM_CONFIG_NODE_OPTIONS': '--test-name-pattern=does-not-match-any-test',
        'npm_config_node-options': '--test-name-pattern=does-not-match-any-test',
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    parent = dict(os.environ)
    assert verify.main(['--suite', 'all']) == 0
    assert dict(os.environ) == parent
    env = execution.calls[0]['kwargs']['env']
    assert all(call['kwargs']['env'] == env for call in execution.calls)
    assert env['KEEP_THIS'] == 'preserved'
    assert Path(env['AUTOCURE_DATA_ROOT']).is_absolute()
    assert env['AUTOCURE_DATA_ROOT'] != inherited['AUTOCURE_DATA_ROOT']
    assert not Path(env['AUTOCURE_DATA_ROOT']).exists()
    expected = {
        'AUTOCURE_PROFILE': 'trusted-local', 'DB_TYPE': 'sqlite', 'AI_PROVIDER': 'mock', 'ENABLE_EMAIL_NOTIFICATIONS': 'false',
        'GIT_PULL_INTERVAL': '0', 'PYTHON_DOTENV_DISABLED': '1', 'PYTHONDONTWRITEBYTECODE': '1',
        'GITHUB_TOKEN': '', 'GITHUB_WEBHOOK_SECRET': '', 'SERVER_HOST': '127.0.0.1',
        'SERVER_PORT': '9292', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1',
        'PYTEST_ADDOPTS': '', 'PYTEST_PLUGINS': '', 'NO_PROXY': '*', 'no_proxy': '*',
        'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8:backslashreplace',
        'NODE_OPTIONS': '', 'npm_config_node_options': '',
    }
    assert {key: env[key] for key in expected} == expected
    assert not {key.upper() for key in env} & {
        'AUTOCURE_PROFILE', 'AUTOCURE_BIND_NON_LOOPBACK',
        'AUTOCURE_TRUSTED_LOCAL_CONTAINER', 'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME',
        'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD', 'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE',
        'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS',
        'AUTOCURE_MAX_REQUEST_BYTES', 'AUTOCURE_MAX_UPLOAD_BYTES',
        'AUTOCURE_MAX_ZIP_ENTRIES', 'AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES',
        'AUTOCURE_MAX_ZIP_FILE_BYTES', 'AUTOCURE_MAX_WS_MESSAGE_BYTES',
        'AUTOCURE_MAX_LOG_MESSAGE_BYTES', 'AUTOCURE_WORKERS',
    } - {'AUTOCURE_PROFILE'}
    assert [key for key in env if key.upper() == 'AUTOCURE_PROFILE'] == ['AUTOCURE_PROFILE']
    assert all(key.upper() not in {
        'AUTOCURE_BIND_NON_LOOPBACK', 'AUTOCURE_TRUSTED_LOCAL_CONTAINER',
        'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME', 'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD',
        'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE',
        'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS',
        'AUTOCURE_MAX_REQUEST_BYTES', 'AUTOCURE_MAX_UPLOAD_BYTES',
        'AUTOCURE_MAX_ZIP_ENTRIES', 'AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES',
        'AUTOCURE_MAX_ZIP_FILE_BYTES', 'AUTOCURE_MAX_WS_MESSAGE_BYTES',
        'AUTOCURE_MAX_LOG_MESSAGE_BYTES', 'AUTOCURE_WORKERS',
    } for key in env)
    assert {key for key in env if key.upper().startswith('PYTEST_')} == {
        'PYTEST_DISABLE_PLUGIN_AUTOLOAD', 'PYTEST_ADDOPTS', 'PYTEST_PLUGINS',
    }
    assert {key: value for key, value in env.items() if key.lower().endswith('_proxy')} == {
        'NO_PROXY': '*', 'no_proxy': '*',
    }
    assert {key: value for key, value in env.items()
            if key.upper().replace('-', '_') in ('NODE_OPTIONS', 'NPM_CONFIG_NODE_OPTIONS')} == {
        'NODE_OPTIONS': '', 'npm_config_node_options': '',
    }
    path, = reports(execution.root / 'test-results/verification')
    console = capsys.readouterr()
    evidence = path.read_text(encoding='utf-8') + console.out + console.err
    assert 'secret-token-sentinel' not in evidence and 'secret-hook-sentinel' not in evidence
    assert mixed_secret not in evidence
    assert 'KEEP_THIS' not in evidence and 'environment' not in read_report(path)


@pytest.mark.parametrize('absolute', [False, True])
def test_artifacts_resolve_from_root_not_callers_directory(execution, tmp_path, monkeypatch, absolute):
    caller = tmp_path / 'some other working directory'
    caller.mkdir()
    monkeypatch.chdir(caller)
    base = tmp_path / 'absolute evidence 雪' if absolute else Path('relative evidence café')
    assert verify.main(['--suite', 'healing', '--artifacts', str(base)]) == 0
    resolved = base if absolute else execution.root / base
    path, = reports(resolved)
    assert all(Path(step['log_path']).parent == path.parent for step in read_report(path)['steps'])
    if not absolute:
        assert not (caller / base).exists()
    assert all(call['kwargs']['cwd'] == execution.root for call in execution.calls)


def test_non_ascii_artifact_paths_work_with_redirected_ascii_console(execution, monkeypatch):
    stdout_bytes, stderr_bytes = io.BytesIO(), io.BytesIO()
    stdout = io.TextIOWrapper(stdout_bytes, encoding='ascii')
    stderr = io.TextIOWrapper(stderr_bytes, encoding='ascii')
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', stdout)
        patch.setattr(sys, 'stderr', stderr)
        result = verify.main(['--suite', 'node'])
        stdout.flush()
        stderr.flush()
    assert result == 0
    path, = reports(execution.root / 'test-results/verification')
    assert str(path) in stdout_bytes.getvalue().decode('utf-8')
    assert stderr_bytes.getvalue() == b''


@pytest.mark.parametrize('failed_index', range(6))
def test_each_command_failure_continues_but_aggregate_stays_failed(execution, failed_index):
    execution.results = [0] * 6
    execution.results[failed_index] = 9
    assert verify.main(['--suite', 'all']) == 1
    assert len(execution.calls) == 6
    path, = reports(execution.root / 'test-results/verification')
    report = read_report(path)
    assert report['status'] == 'failed' and report['finished_at'] is not None
    assert report['steps'][failed_index]['status'] == 'failed'
    assert report['steps'][failed_index]['exit_code'] == 9
    assert all(step['status'] == 'passed' for index, step in enumerate(report['steps'])
               if index != failed_index)


@pytest.mark.parametrize('error,code', [(FileNotFoundError('missing executable'), 127),
                                       (PermissionError('not executable'), 126),
                                       (OSError('launch failed'), 126)])
def test_launch_errors_are_distinct_and_do_not_stop_evidence(execution, error, code):
    execution.results = [error]
    assert verify.main(['--suite', 'node']) == 1
    assert len(execution.calls) == 3
    path, = reports(execution.root / 'test-results/verification')
    report = read_report(path)
    assert report['status'] == 'failed'
    assert (report['steps'][0]['status'], report['steps'][0]['exit_code']) == ('failed', code)
    assert report['steps'][0]['error'] == str(error)
    assert [step['status'] for step in report['steps'][1:]] == ['passed', 'passed']


@pytest.mark.parametrize('host,npm_cmd_found,expected_npm,lookups', [
    ('win32', True, '/tools/npm.cmd', ['node', 'npm.cmd']),
    ('win32', False, '/tools/npm', ['node', 'npm.cmd', 'npm']),
    ('linux', True, '/tools/npm', ['node', 'npm']),
])
def test_node_executable_resolution(monkeypatch, tmp_path, host, npm_cmd_found, expected_npm, lookups):
    seen = []

    def which(name):
        seen.append(name)
        return None if name == 'npm.cmd' and not npm_cmd_found else f'/tools/{name}'

    monkeypatch.setattr(verify.shutil, 'which', which)
    with monkeypatch.context() as patch:
        patch.setattr(verify.sys, 'platform', host)
        steps = verify._plan_steps('node', tmp_path)
    assert seen == lookups
    assert [step['command'] for step in steps] == [
        ['/tools/node', '--version'], [expected_npm, '--version'],
        [expected_npm, '--node-options=', 'test'],
    ]


def test_missing_node_tools_are_failed_not_silently_skipped(execution, monkeypatch):
    monkeypatch.setattr(verify.shutil, 'which', lambda name: None)
    execution.results = [FileNotFoundError('no tool')] * 3
    assert verify.main(['--suite', 'node']) == 1
    path, = reports(execution.root / 'test-results/verification')
    assert [step['exit_code'] for step in read_report(path)['steps']] == [127, 127, 127]
    assert execution.calls[0]['command'][0] == 'node'


@pytest.mark.parametrize('failure', ['open', 'finish'])
def test_log_errors_are_failed_one_and_other_commands_continue(execution, monkeypatch, failure):
    real_open = Path.open

    @contextmanager
    def broken_finish(path, *args, **kwargs):
        with real_open(path, *args, **kwargs) as stream:
            yield stream
        raise OSError('log finish failed')

    def open_log(path, *args, **kwargs):
        if path.name == '01-pip-check.log':
            if failure == 'open':
                raise OSError('log open failed')
            return broken_finish(path, *args, **kwargs)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', open_log)
    assert verify.main(['--suite', 'all']) == 1
    assert len(execution.calls) == (5 if failure == 'open' else 6)
    path, = reports(execution.root / 'test-results/verification')
    report = read_report(path)
    step = report['steps'][0]
    assert (step['status'], step['exit_code'], step['error']) == ('failed', 1, f'log {failure} failed')
    assert report['status'] == 'failed'
    assert all(step['status'] == 'passed' for step in report['steps'][1:])


def test_log_finish_failure_cannot_hide_keyboard_interrupt(execution, monkeypatch):
    execution.results = [KeyboardInterrupt()]
    real_open = Path.open

    @contextmanager
    def broken_finish(path, *args, **kwargs):
        try:
            with real_open(path, *args, **kwargs) as stream:
                yield stream
        finally:
            raise OSError('close failed during interrupt')

    def open_log(path, *args, **kwargs):
        if path.suffix == '.log':
            return broken_finish(path, *args, **kwargs)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', open_log)
    assert verify.main(['--suite', 'all']) == 130
    assert len(execution.calls) == 1
    path, = reports(execution.root / 'test-results/verification')
    report = read_report(path)
    assert report['status'] == 'interrupted'
    assert (report['steps'][0]['status'], report['steps'][0]['exit_code']) == ('interrupted', 130)
    assert all(step['status'] == 'not_run' for step in report['steps'][1:])


@pytest.mark.parametrize('interrupted', [False, True])
def test_prior_success_is_untouched_and_never_attributed_to_new_run(execution, interrupted):
    base = execution.root / 'test-results/verification'
    old = base / 'prior-passing-run'
    old.mkdir(parents=True)
    previous = {
        'verification.json': b'{"status":"passed","run_id":"prior-passing-run"}',
        'python.xml': b'<testsuite failures="0"/>', '01-pip-check.log': b'old evidence\n',
    }
    for name, content in previous.items():
        (old / name).write_bytes(content)
    execution.results = [0, KeyboardInterrupt() if interrupted else 5]
    assert verify.main(['--suite', 'all']) == (130 if interrupted else 1)
    new_paths = [path for path in reports(base) if path.parent != old]
    path, = new_paths
    report = read_report(path)
    assert report['run_id'] == path.parent.name and report['run_id'] != old.name
    assert report['status'] == ('interrupted' if interrupted else 'failed')
    assert report['finished_at'] is not None
    assert {entry.name: entry.read_bytes() for entry in old.iterdir()} == previous
    assert not (path.parent / 'python.xml').exists()
    assert all(Path(step['log_path']).parent == path.parent for step in report['steps'])
    if interrupted:
        assert len(execution.calls) == 2
        assert [(step['status'], step['exit_code']) for step in report['steps']] == [
            ('passed', 0), ('interrupted', 130), *[('not_run', None)] * 4,
        ]
        assert report['steps'][1]['error']
        assert all(not Path(step['log_path']).exists() for step in report['steps'][2:])
    else:
        assert len(execution.calls) == 6


def test_two_invocations_have_unique_data_and_artifact_roots(execution):
    assert verify.main(['--suite', 'node']) == verify.main(['--suite', 'node']) == 0
    paths = reports(execution.root / 'test-results/verification')
    assert len(paths) == 2 and paths[0].parent != paths[1].parent
    data_roots = {call['kwargs']['env']['AUTOCURE_DATA_ROOT'] for call in execution.calls}
    assert len(data_roots) == 2 and all(not Path(root).exists() for root in data_roots)


def test_concurrent_invocations_have_exclusive_artifact_directories(execution, monkeypatch):
    def run(step, env):
        step.update(status='passed', exit_code=0)

    monkeypatch.setattr(verify, '_run_step', run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: verify.main(['--suite', 'node']), range(2)))
    assert results == [0, 0]
    paths = reports(execution.root / 'test-results/verification')
    assert len(paths) == 2
    assert {read_report(path)['run_id'] for path in paths} == {path.parent.name for path in paths}
    assert all(read_report(path)['status'] == 'passed' for path in paths)


@pytest.mark.parametrize('fail_at,launched', [(1, 0), (2, 0), (3, 1), (4, 1), (7, 3), (8, 3)])
def test_report_update_errors_stop_launches_and_attempt_failed_final_report(
        execution, monkeypatch, fail_at, launched, capsys):
    write = verify._write_report
    writes = 0

    def fail_once(path, report):
        nonlocal writes
        writes += 1
        if writes == fail_at:
            raise OSError('report sentinel failure')
        write(path, report)

    monkeypatch.setattr(verify, '_write_report', fail_once)
    assert verify.main(['--suite', 'node']) == 1
    assert len(execution.calls) == launched
    path, = reports(execution.root / 'test-results/verification')
    report = read_report(path)
    assert report['status'] == 'failed' and report['error'] == 'report sentinel failure'
    assert report['finished_at'] is not None
    assert [step['status'] for step in report['steps']] == ['passed'] * launched + ['not_run'] * (3 - launched)
    assert all(step['exit_code'] is None for step in report['steps'][launched:])
    console = capsys.readouterr()
    assert 'report sentinel failure' in console.err and f'Report: {path}' in console.out


def test_persistently_unwritable_report_is_not_announced(execution, monkeypatch, capsys):
    def fail(path, report):
        raise OSError('filesystem unavailable')

    monkeypatch.setattr(verify, '_write_report', fail)
    assert verify.main(['--suite', 'all']) == 1
    assert not execution.calls and not reports(execution.root / 'test-results/verification')
    console = capsys.readouterr()
    assert 'filesystem unavailable' in console.err and 'Report:' not in console.out


def test_report_failure_while_recording_interrupt_returns_failure(execution, monkeypatch):
    write = verify._write_report
    execution.results = [KeyboardInterrupt()]

    def fail_interrupted(path, report):
        if report['status'] == 'interrupted':
            raise OSError('interrupt report failed')
        write(path, report)

    monkeypatch.setattr(verify, '_write_report', fail_interrupted)
    assert verify.main(['--suite', 'node']) == 1
    assert len(execution.calls) == 1
    path, = reports(execution.root / 'test-results/verification')
    report = read_report(path)
    assert report['status'] == 'failed' and report['error'] == 'interrupt report failed'
    assert [step['status'] for step in report['steps']] == ['interrupted', 'not_run', 'not_run']


@pytest.mark.parametrize('interrupt_at,launched,statuses', [
    (1, 0, ['not_run', 'not_run', 'not_run']),
    (2, 0, ['interrupted', 'not_run', 'not_run']),
    (3, 1, ['interrupted', 'not_run', 'not_run']),
    (8, 3, ['passed', 'passed', 'passed']),
])
def test_interrupts_during_report_updates_are_finalized(
        execution, monkeypatch, interrupt_at, launched, statuses):
    write = verify._write_report
    writes = 0

    def interrupt_once(path, report):
        nonlocal writes
        writes += 1
        if writes == interrupt_at:
            raise KeyboardInterrupt()
        write(path, report)

    monkeypatch.setattr(verify, '_write_report', interrupt_once)
    assert verify.main(['--suite', 'node']) == 130
    assert len(execution.calls) == launched
    path, = reports(execution.root / 'test-results/verification')
    report = read_report(path)
    assert report['status'] == 'interrupted' and report['finished_at'] is not None
    assert [step['status'] for step in report['steps']] == statuses
    for step in report['steps']:
        expected = {'not_run': None, 'interrupted': 130, 'passed': 0}[step['status']]
        assert step['exit_code'] == expected


def test_directory_creation_error_never_launches(execution, capsys):
    base = execution.root / 'occupied'
    base.write_text('keep me', encoding='utf-8')
    assert verify.main(['--suite', 'node', '--artifacts', str(base)]) == 1
    assert not execution.calls and base.read_text(encoding='utf-8') == 'keep me'
    console = capsys.readouterr()
    assert 'Verification error:' in console.err and 'Report:' not in console.out


def test_invalid_suite_does_not_create_artifacts_or_launch(execution):
    with pytest.raises(SystemExit) as error:
        verify.main(['--suite', 'unknown'])
    assert error.value.code == 2
    assert not execution.calls and not (execution.root / 'test-results').exists()


def test_atomic_report_replace_and_failure_preserve_previous_snapshot(tmp_path, monkeypatch):
    path = tmp_path / 'verification.json'
    before = {'status': 'running', 'message': '雪 café'}
    verify._write_report(path, before)
    original = path.read_bytes()
    seen = []

    def fail_replace(source, destination):
        seen.append(source)
        assert source.parent == destination.parent == tmp_path
        assert source != destination == path
        assert read_report(source) == {'status': 'passed'}
        assert path.read_bytes() == original
        raise PermissionError('replace failed')

    monkeypatch.setattr(verify.os, 'replace', fail_replace)
    with pytest.raises(PermissionError, match='replace failed'):
        verify._write_report(path, {'status': 'passed'})
    assert len(seen) == 1 and path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]
    assert read_report(path) == before


def test_package_metadata_is_sorted_and_unnamed_entries_are_ignored(monkeypatch):
    distributions = [SimpleNamespace(metadata={'Name': 'zeta'}, version='2.0'),
                     SimpleNamespace(metadata={}, version='unknown'),
                     SimpleNamespace(metadata={'Name': 'Alpha'}, version='1.0')]
    monkeypatch.setattr(verify.metadata, 'distributions', lambda: iter(distributions))
    assert list(verify._installed_packages().items()) == [('Alpha', '1.0'), ('zeta', '2.0')]


def test_runner_imports_only_standard_library_modules():
    tree = ast.parse((ROOT / 'scripts/verify.py').read_text(encoding='utf-8'))
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imports.add(node.module.split('.')[0])
    assert imports <= sys.stdlib_module_names


def test_real_non_ascii_child_output_is_streamed_as_utf8(execution, tmp_path, monkeypatch):
    monkeypatch.setattr(verify.subprocess, 'run', REAL_RUN)
    monkeypatch.setenv('PYTHONIOENCODING', 'ascii')
    data = tmp_path / 'isolated data 雪'
    data.mkdir()
    log = tmp_path / 'child output café 雪.log'
    step = dict(name='unicode-child', status='running', exit_code=None, error=None,
                command=[sys.executable, '-c',
                         "import sys; print('snow \\u96ea caf\\u00e9', flush=True); "
                         "print('stderr \\u03bb', file=sys.stderr, flush=True)"],
                log_path=str(log))
    verify._run_step(step, verify._child_environment(str(data)))
    assert (step['status'], step['exit_code'], step['error']) == ('passed', 0, None)
    assert log.read_text(encoding='utf-8').splitlines() == ['snow 雪 café', 'stderr λ']
    assert not execution.calls


@pytest.mark.parametrize('via_npm', [False, True], ids=['node-options', 'npm-config'])
def test_real_node_filters_cannot_suppress_a_failing_canary(tmp_path, monkeypatch, via_npm):
    node = shutil.which('node')
    npm = shutil.which('npm.cmd' if sys.platform == 'win32' else 'npm')
    if node is None or (via_npm and npm is None):
        pytest.skip('Node/npm required for the real test-filter canary')
    monkeypatch.setattr(verify, 'ROOT', tmp_path)
    (tmp_path / 'canary.cjs').write_text(
        "require('node:test')('must-run', () => { throw new Error('canary-ran'); });\n",
        encoding='utf-8')
    (tmp_path / 'package.json').write_text(json.dumps({
        'name': 'autocure-local-canary', 'private': True,
        'scripts': {'test': 'node --test canary.cjs'},
    }), encoding='utf-8')
    filter_option = '--test-name-pattern=does-not-match-any-test'
    if via_npm:
        # Empty npm_config values alone cannot override this project config.
        (tmp_path / '.npmrc').write_text(f'node-options={filter_option}\n', encoding='utf-8')
        monkeypatch.setenv('npm_config_node_options', filter_option)
        monkeypatch.delenv('NODE_OPTIONS', raising=False)
        unguarded = [npm, 'test']
        command = verify._plan_steps('node', tmp_path)[-1]['command']
    else:
        monkeypatch.setenv('NODE_OPTIONS', filter_option)
        unguarded = command = [node, '--test', 'canary.cjs']
    before = REAL_RUN(unguarded, cwd=tmp_path, env=dict(os.environ), capture_output=True,
                      text=True, encoding='utf-8', errors='replace', timeout=30)
    assert before.returncode == 0, before.stdout + before.stderr
    assert 'canary-ran' not in before.stdout
    log = tmp_path / 'guarded-canary.log'
    step = dict(name='guarded-canary', command=command, log_path=str(log),
                status='running', exit_code=None, error=None)
    verify._run_step(step, verify._child_environment(str(tmp_path / 'data')))
    assert (step['status'], step['exit_code']) == ('failed', 1)
    assert 'canary-ran' in log.read_text(encoding='utf-8')
