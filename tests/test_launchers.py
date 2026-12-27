"""Exercise launcher configuration, partial starts and shutdown paths."""

import os
from pathlib import Path
import signal
import subprocess
import sys
from unittest.mock import Mock

import pytest

from demo_services import start_all


ROOT = Path(__file__).resolve().parents[1]


def test_quickstart_requires_jsonschema_even_for_mock(monkeypatch, capsys):
    import quickstart

    monkeypatch.setenv('AI_PROVIDER', 'mock')
    monkeypatch.setattr(quickstart, 'find_spec', lambda name: None if name == 'jsonschema' else True)
    assert not quickstart.check_prerequisites()
    assert 'Missing modules: jsonschema' in capsys.readouterr().err


def test_quickstart_defaults_overrides_and_bad_configuration(tmp_path):
    env = dict(os.environ, AUTOCURE_DATA_ROOT=str(tmp_path), PYTHON_DOTENV_DISABLED='1')
    for key in list(env):
        if key.upper() in {'AUTOCURE_PROFILE', 'AUTOCURE_BIND_NON_LOOPBACK',
                           'AUTOCURE_TRUSTED_LOCAL_CONTAINER',
                           'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME',
                           'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD',
                           'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE',
                           'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS',
                           'AUTOCURE_MAX_REQUEST_BYTES', 'AUTOCURE_MAX_UPLOAD_BYTES',
                           'AUTOCURE_MAX_ZIP_ENTRIES', 'AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES',
                           'AUTOCURE_MAX_ZIP_FILE_BYTES', 'AUTOCURE_MAX_WS_MESSAGE_BYTES',
                           'AUTOCURE_MAX_LOG_MESSAGE_BYTES', 'AUTOCURE_WORKERS'}:
            env.pop(key)
    for key in ('SERVER_PORT', 'SERVER_HOST', 'DB_TYPE', 'AI_PROVIDER'):
        env.pop(key, None)

    def check(**overrides):
        return subprocess.run([sys.executable, '-B', ROOT / 'quickstart.py', '--check'], cwd=tmp_path,
                              env={**env, **overrides}, timeout=20, capture_output=True, text=True)

    default = check()
    assert default.returncode == 0 and '127.0.0.1:9292 (sqlite, mock)' in default.stdout
    changed = check(SERVER_HOST='localhost', SERVER_PORT='8250', AI_PROVIDER='azure', DB_TYPE='postgres')
    assert changed.returncode == 0 and 'localhost:8250 (postgres, azure)' in changed.stdout
    invalid = check(SERVER_PORT='65536', DB_TYPE='no-backend', AI_PROVIDER='missing')
    assert invalid.returncode == 1 and all(k in invalid.stderr for k in ('SERVER_PORT', 'DB_TYPE', 'AI_PROVIDER'))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('flags,selected', [([], ['inventory', 'payment', 'notification', 'analytics']),
                                             (['--equipped'], ['inventory', 'payment']),
                                             (['--bare'], ['notification', 'analytics'])])
def test_group_interrupt_stops_only_selected_services(monkeypatch, flags, selected):
    children = {}
    original = signal.getsignal(signal.SIGINT)

    def launch(argv, *, cwd, env, stdin):
        assert stdin == subprocess.DEVNULL
        name = Path(argv[-1]).stem.removesuffix('_service')
        assert Path(argv[-1]).is_file() and Path(argv[-1]).parent == cwd
        assert env['AUTOCURE_WS'] == f'ws://127.0.0.1/ws/logs/{name}-svc'
        child = Mock()
        child.poll.return_value = None
        children[name] = child
        if len(children) == len(selected):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
        return child

    monkeypatch.setenv('AUTOCURE_WS', 'ws://127.0.0.1/ws/logs/{user_id}')
    monkeypatch.setattr(subprocess, 'Popen', launch)
    assert start_all.main(flags) == 0
    assert list(children) == selected and signal.getsignal(signal.SIGINT) is original
    for child in children.values():
        child.terminate.assert_called_once()
        child.wait.assert_called()
        child.kill.assert_not_called()


def test_group_rejects_shared_url_and_reaps_children_on_launch_failure(monkeypatch):
    first = Mock()
    first.poll.return_value = None
    first.wait.side_effect = [subprocess.TimeoutExpired('demo', 5), 0]
    launch = Mock(side_effect=[first, OSError('launch failed')])
    monkeypatch.setattr(subprocess, 'Popen', launch)
    monkeypatch.setenv('AUTOCURE_WS', 'ws://127.0.0.1/ws/logs/shared')
    with pytest.raises(SystemExit, match='2'):
        start_all.main([])
    launch.assert_not_called()
    monkeypatch.delenv('AUTOCURE_WS')
    assert start_all.main([]) == 1
    first.terminate.assert_called_once()
    first.kill.assert_called_once()
    assert first.wait.call_count == 2 and first.wait.call_args.kwargs['timeout'] <= 2


def test_unexpected_child_exit_is_reported_and_stops_group(monkeypatch):
    failed, running = Mock(), Mock()
    failed.poll.return_value = 7
    running.poll.return_value = None
    monkeypatch.delenv('AUTOCURE_WS', raising=False)
    monkeypatch.setattr(subprocess, 'Popen', Mock(side_effect=[failed, running]))
    assert start_all.main(['--bare']) == 7
    failed.terminate.assert_not_called()
    running.terminate.assert_called_once()
