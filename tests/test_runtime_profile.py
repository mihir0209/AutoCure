"""H2a runtime profile, startup guard and production bootstrap tests."""

import base64
import hashlib
import os
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from auth import AuthManager, hash_password, verify_password
from config import load_config
from runtime_profile import (
    StartupConfigurationError,
    parse_truth,
    validate_bootstrap_credentials,
    validate_profile_env,
    validate_profile_settings,
)


ROOT = Path(__file__).resolve().parents[1]
TEST_TOKEN_KEY = base64.urlsafe_b64encode(b"0" * 32).decode("ascii")
H2A_KEYS = {
    'AUTOCURE_PROFILE', 'AUTOCURE_BIND_NON_LOOPBACK', 'AUTOCURE_TRUSTED_LOCAL_CONTAINER',
    'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME', 'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD',
    'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE',
    'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS',
    'AUTOCURE_MAX_REQUEST_BYTES', 'AUTOCURE_MAX_UPLOAD_BYTES',
    'AUTOCURE_MAX_ZIP_ENTRIES', 'AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES',
    'AUTOCURE_MAX_ZIP_FILE_BYTES', 'AUTOCURE_MAX_WS_MESSAGE_BYTES',
    'AUTOCURE_MAX_LOG_MESSAGE_BYTES', 'AUTOCURE_WORKERS',
}


def _clean_env(**values):
    env = {key: value for key, value in os.environ.items() if key.upper() not in H2A_KEYS}
    env.update(PYTHON_DOTENV_DISABLED='1', PYTHONDONTWRITEBYTECODE='1', **values)
    return env


def _legacy(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('ascii'), 120000).hex()


def _ns(**overrides):
    base = dict(
        profile='production', server=SimpleNamespace(host='127.0.0.1'),
        bind_non_loopback='', trusted_local_container='',
        bootstrap_admin_username='admin', bootstrap_admin_password='Strong bootstrap pass 123!',
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_pure_profile_parsing_and_defaults(monkeypatch):
    assert parse_truth('', 'x') is False and parse_truth(' 0 ', 'x') is False
    assert parse_truth('1', 'x') is True
    with pytest.raises(StartupConfigurationError, match='must be 0 or 1'):
        parse_truth('yes', 'AUTOCURE_BIND_NON_LOOPBACK')
    for host in ('127.0.0.1', '::1', 'localhost', ' LOCALHOST ', ' 127.0.0.1 '):
        settings = validate_profile_settings(_ns(profile=' trusted-local ', server=SimpleNamespace(host=host)))
        assert settings.profile == 'trusted-local' and settings.host == host.strip().lower()
    for host in ('0.0.0.0', '::', 'example.com', ''):
        with pytest.raises(StartupConfigurationError):
            validate_profile_settings(_ns(profile='trusted-local', server=SimpleNamespace(host=host)))
    settings = validate_profile_settings(_ns(profile='trusted-local', server=SimpleNamespace(host='0.0.0.0'),
                                            trusted_local_container='1'))
    assert settings.host == '0.0.0.0' and settings.trusted_local_container
    with pytest.raises(StartupConfigurationError, match='AUTOCURE_BIND_NON_LOOPBACK=1 is not allowed'):
        validate_profile_settings(_ns(profile='trusted-local', bind_non_loopback='1'))
    with pytest.raises(StartupConfigurationError, match='non-loopback listener requires'):
        validate_profile_settings(_ns(profile='production', server=SimpleNamespace(host='0.0.0.0')))
    settings = validate_profile_settings(_ns(profile='production', server=SimpleNamespace(host=' 0.0.0.0 '),
                                            bind_non_loopback='1'))
    assert settings.host == '0.0.0.0' and settings.bind_non_loopback
    with pytest.raises(StartupConfigurationError, match='AUTOCURE_PROFILE'):
        validate_profile_settings(_ns(profile='staging'))
    with pytest.raises(StartupConfigurationError, match='SERVER_HOST'):
        validate_profile_settings(_ns(server=SimpleNamespace(host='')))


def test_bootstrap_credential_validation_and_env_validation(monkeypatch):
    assert validate_bootstrap_credentials('  admin  ', 'Strong pass 123!') == ('admin', 'Strong pass 123!')
    for valid_password in ('a' * 12, 'a' * 256, '  Strong pass 123!  '):
        assert validate_bootstrap_credentials('admin', valid_password) == ('admin', valid_password)
    for username, password in [
        ('ab', 'Strong pass 123!'), ('a' * 65, 'Strong pass 123!'),
        ('bad user', 'Strong pass 123!'), ('bad!user', 'Strong pass 123!'),
        ('admin', 'short'), ('admin', 'a' * 11), ('admin', 'A' * 257),
        ('A' * 12, 'a' * 12), ('admin', None), ('admin', 123456789012),
    ]:
        with pytest.raises(StartupConfigurationError, match='Invalid bootstrap credentials') as exc:
            validate_bootstrap_credentials(username, password)
        assert str(password) not in str(exc.value)
    settings, issues = validate_profile_env({'AUTOCURE_PROFILE': 'trusted-local'})
    assert settings and issues == [] and settings.host == '127.0.0.1'
    settings, issues = validate_profile_env({'AUTOCURE_PROFILE': 'bogus'})
    assert settings is None and issues == ['AUTOCURE_PROFILE must be production or trusted-local']
    settings, issues = validate_profile_env({})
    assert settings is None and issues == ['Invalid bootstrap credentials']
    monkeypatch.delenv('AUTOCURE_PROFILE', raising=False)
    monkeypatch.delenv('AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD', raising=False)
    monkeypatch.delenv('SERVER_HOST', raising=False)
    monkeypatch.setenv('AUTOCURE_TOKEN_KEY', TEST_TOKEN_KEY)
    default_cfg = load_config()
    assert default_cfg.profile == 'production' and default_cfg.server.host == '127.0.0.1'
    assert default_cfg.bootstrap_admin_username == 'admin' and default_cfg.bootstrap_admin_password == ''
    assert default_cfg.bind_non_loopback == '' and default_cfg.trusted_local_container == ''
    monkeypatch.setenv('AUTOCURE_PROFILE', 'production')
    monkeypatch.setenv('AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD', 'Strong bootstrap pass 123!')
    cfg = load_config()
    assert cfg.profile == 'production' and cfg.server.host == '127.0.0.1'
    assert cfg.bootstrap_admin_username == 'admin'
    assert cfg.bind_non_loopback == '' and cfg.trusted_local_container == ''


def test_runtime_profile_import_has_no_side_effect_modules():
    import subprocess
    import sys
    code = (
        "import sys; from pathlib import Path; sys.path.insert(0, str(Path.cwd()/'src')); "
        "import runtime_profile; bad={'config','utils.logger','database','auth'}; "
        "assert not (bad & set(sys.modules)), bad & set(sys.modules)"
    )
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=ROOT,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_quickstart_check_defaults_production_override_and_errors(tmp_path):
    import subprocess
    import sys
    script = str(ROOT / 'quickstart.py')

    def check(env, **override):
        return subprocess.run([sys.executable, '-B', script, '--check'], cwd=tmp_path,
                              env={**env, **override}, capture_output=True, text=True, timeout=30)

    default = check(_clean_env(AUTOCURE_DATA_ROOT=str(tmp_path)))
    assert default.returncode == 0 and '127.0.0.1:9292 (sqlite, mock)' in default.stdout
    production = check(_clean_env(AUTOCURE_DATA_ROOT=str(tmp_path)), AUTOCURE_PROFILE='production',
                       AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!',
                       AUTOCURE_TOKEN_KEY=TEST_TOKEN_KEY)
    assert production.returncode == 0 and '127.0.0.1:9292' in production.stdout
    missing = check(_clean_env(AUTOCURE_DATA_ROOT=str(tmp_path)), AUTOCURE_PROFILE='production',
                    AUTOCURE_TOKEN_KEY=TEST_TOKEN_KEY)
    assert missing.returncode == 1 and 'Invalid bootstrap credentials' in missing.stderr
    invalid = check(_clean_env(AUTOCURE_DATA_ROOT=str(tmp_path)), SERVER_PORT='65536',
                    DB_TYPE='no-backend', AI_PROVIDER='missing', AUTOCURE_PROFILE='staging')
    assert invalid.returncode == 1
    assert all(part in invalid.stderr for part in ('SERVER_PORT', 'DB_TYPE', 'AI_PROVIDER', 'AUTOCURE_PROFILE'))
    assert invalid.stderr.index('DB_TYPE') < invalid.stderr.index('AI_PROVIDER') < invalid.stderr.index('SERVER_PORT')
    assert invalid.stderr.index('SERVER_PORT') < invalid.stderr.index('AUTOCURE_PROFILE')
    assert not list(tmp_path.iterdir())
    nonint = check(_clean_env(AUTOCURE_DATA_ROOT=str(tmp_path)), SERVER_PORT='not-a-port')
    assert nonint.returncode == 1 and 'SERVER_PORT' in nonint.stderr and 'Traceback' not in nonint.stderr
    bad_db_port = check(_clean_env(AUTOCURE_DATA_ROOT=str(tmp_path)), DB_PORT='bad', DB_TYPE='postgres')
    assert bad_db_port.returncode == 1 and 'Traceback' not in bad_db_port.stderr
    assert not list(tmp_path.iterdir())


def test_quickstart_check_import_boundaries(tmp_path):
    import subprocess
    import sys
    # Successful --check imports/validates config and prints, but never imports main.
    success_code = (
        "import builtins, sys; from pathlib import Path; "
        f"sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'src')!r}]; import quickstart; "
        "real = builtins.__import__\n"
        "def guard(name, *args, **kwargs):\n"
        "    level = kwargs.get('level', args[3] if len(args) > 3 else 0)\n"
        "    if level == 0 and (name == 'main' or name.startswith('main.')):\n"
        "        raise AssertionError('main imported')\n"
        "    return real(name, *args, **kwargs)\n"
        "builtins.__import__ = guard\n"
        "rc = quickstart.main(['--check']); print('CHECK_RC', rc); raise SystemExit(rc)"
    )
    success = subprocess.run([sys.executable, '-I', '-B', '-c', success_code], cwd=tmp_path,
                             env=_clean_env(AUTOCURE_DATA_ROOT=str(tmp_path)), capture_output=True,
                             text=True, timeout=30)
    assert success.returncode == 0 and 'CHECK_RC 0' in success.stdout, success.stderr
    # Failed prerequisites return before importing config.
    failure_code = (
        "import builtins, sys; from pathlib import Path; "
        f"sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'src')!r}]; import quickstart; "
        "real_spec = quickstart.find_spec; "
        "quickstart.find_spec = lambda name: None if name == 'jsonschema' else real_spec(name); "
        "real = builtins.__import__\n"
        "def guard(name, *args, **kwargs):\n"
        "    level = kwargs.get('level', args[3] if len(args) > 3 else 0)\n"
        "    if level == 0 and (name == 'config' or name.startswith('config.')):\n"
        "        raise AssertionError('config imported')\n"
        "    return real(name, *args, **kwargs)\n"
        "builtins.__import__ = guard\n"
        "assert quickstart.check_prerequisites() is False\n"
    )
    failure = subprocess.run([sys.executable, '-I', '-B', '-c', failure_code], cwd=tmp_path,
                             env=_clean_env(AUTOCURE_DATA_ROOT=str(tmp_path)), capture_output=True,
                             text=True, timeout=30)
    assert failure.returncode == 0 and 'Missing modules: jsonschema' in failure.stderr
    assert not list(tmp_path.iterdir())


def _run_main_import(tmp_path, **env):
    import subprocess
    import sys
    code = (
        "import sys; from pathlib import Path; sys.path.insert(0, str(Path.cwd()/'src')); "
        "import main; print('PROFILE=' + main.PROFILE); "
        "print('USERS=' + ','.join(f'{u.username}:{u.role}:{u.disabled}' for u in main._auth.list_users()))"
    )
    base = _clean_env(AUTOCURE_DATA_ROOT=str(tmp_path), DB_TYPE='sqlite', AI_PROVIDER='mock',
                      AUTOCURE_TOKEN_KEY=TEST_TOKEN_KEY)
    base.update(env)
    return subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=ROOT, env=base,
                          capture_output=True, text=True, timeout=60)


def _run_main_entrypoint(tmp_path, root, **env):
    import subprocess
    import sys
    marker = tmp_path / 'listener-started'
    code = (
        "import runpy, sys, uvicorn; from pathlib import Path; "
        "sys.path.insert(0, str(Path.cwd()/'src')); "
        f"uvicorn.run = lambda *a, **k: Path({str(marker)!r}).write_text('started'); "
        "runpy.run_path(str(Path.cwd()/'src'/'main.py'), run_name='__main__')"
    )
    base = _clean_env(AUTOCURE_DATA_ROOT=str(root), DB_TYPE='sqlite', AI_PROVIDER='mock',
                      AUTOCURE_TOKEN_KEY=TEST_TOKEN_KEY)
    base.update(env)
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=ROOT, env=base,
                            capture_output=True, text=True, timeout=60)
    return result, marker


@pytest.mark.parametrize('bad_env, expected', [
    ({}, 'Invalid bootstrap credentials'),
    ({'AUTOCURE_PROFILE': 'bogus'}, 'AUTOCURE_PROFILE'),
    ({'AUTOCURE_PROFILE': 'production'}, 'Invalid bootstrap credentials'),
    ({'AUTOCURE_PROFILE': 'production', 'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD': 'short'},
     'Invalid bootstrap credentials'),
    ({'AUTOCURE_PROFILE': 'production', 'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME': 'bad name',
      'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD': 'Strong bootstrap pass 123!'}, 'Invalid bootstrap credentials'),
    ({'AUTOCURE_PROFILE': 'production', 'SERVER_HOST': '0.0.0.0',
      'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD': 'Strong bootstrap pass 123!'}, 'non-loopback listener requires'),
    ({'AUTOCURE_PROFILE': 'production', 'SERVER_HOST': '',
      'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD': 'Strong bootstrap pass 123!'}, 'SERVER_HOST must not be empty'),
    ({'AUTOCURE_PROFILE': 'production', 'AUTOCURE_BIND_NON_LOOPBACK': 'yes',
      'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD': 'Strong bootstrap pass 123!'},
     'AUTOCURE_BIND_NON_LOOPBACK must be 0 or 1'),
    ({'AUTOCURE_PROFILE': 'production', 'AUTOCURE_TRUSTED_LOCAL_CONTAINER': '2',
      'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD': 'Strong bootstrap pass 123!'},
     'AUTOCURE_TRUSTED_LOCAL_CONTAINER must be 0 or 1'),
    ({'AUTOCURE_PROFILE': 'trusted-local', 'SERVER_HOST': '0.0.0.0'},
     'trusted-local requires a loopback listener'),
    ({'AUTOCURE_PROFILE': 'trusted-local', 'SERVER_HOST': '0.0.0.0',
      'AUTOCURE_TRUSTED_LOCAL_CONTAINER': '1', 'AUTOCURE_BIND_NON_LOOPBACK': '1'},
     'AUTOCURE_BIND_NON_LOOPBACK=1 is not allowed'),
])
def test_startup_configuration_errors_fail_closed_before_files(tmp_path, bad_env, expected):
    root = tmp_path / 'data'
    result, marker = _run_main_entrypoint(tmp_path, root, **bad_env)
    assert result.returncode == 1
    assert 'AutoCure configuration error:' in result.stderr and expected in result.stderr
    assert 'Traceback' not in result.stderr
    for value in ('Strong bootstrap pass 123!', 'short', 'bad name'):
        assert value not in result.stderr
    assert not marker.exists() and not root.exists() and not list(tmp_path.iterdir())


def test_startup_bootstrap_exception_converts_without_secret(tmp_path):
    root = tmp_path / 'bootstrap-fail'
    result = _run_main_import(root, AUTOCURE_PROFILE='production',
                              AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!',
                              DB_TYPE='postgres', DB_HOST='127.0.0.1', DB_PORT='1')
    assert result.returncode != 0 and 'AutoCure bootstrap error:' in result.stderr
    assert result.stderr.strip().startswith('AutoCure bootstrap error: ')
    assert result.stderr.strip().split(':', 1)[1].strip().isidentifier()
    assert 'Traceback' not in result.stderr
    assert 'Strong bootstrap pass 123!' not in result.stderr


def test_startup_trusted_local_container_host_rules(tmp_path):
    result = _run_main_import(tmp_path / 'container', AUTOCURE_PROFILE='trusted-local',
                              SERVER_HOST='0.0.0.0', AUTOCURE_TRUSTED_LOCAL_CONTAINER='1')
    assert result.returncode == 0, result.stderr
    assert 'PROFILE=trusted-local' in result.stdout and 'admin:admin:False' in result.stdout
    rejected = _run_main_import(tmp_path / 'not-container', AUTOCURE_PROFILE='trusted-local',
                                SERVER_HOST='0.0.0.0', AUTOCURE_TRUSTED_LOCAL_CONTAINER='0')
    assert rejected.returncode == 1 and 'AutoCure configuration error:' in rejected.stderr
    assert not (tmp_path / 'not-container').exists()


def test_startup_production_explicit_non_loopback_bind_succeeds(tmp_path):
    result = _run_main_import(tmp_path / 'prod-bind', AUTOCURE_PROFILE='production',
                              SERVER_HOST='0.0.0.0', AUTOCURE_BIND_NON_LOOPBACK='1',
                              AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!')
    assert result.returncode == 0, result.stderr
    assert 'PROFILE=production' in result.stdout and 'admin:admin:False' in result.stdout


def test_production_bootstrap_rotates_admin_disables_legacy_and_keeps_unrelated(tmp_path):
    import sqlite3
    db = tmp_path / 'data' / 'auth.db'
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute('CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, '
                 'password_hash TEXT NOT NULL, salt TEXT NOT NULL, role TEXT NOT NULL DEFAULT \'admin\', '
                 'created_at TEXT NOT NULL)')
    legacy_salt = '11' * 32
    viewer_salt = '22' * 32
    strong_salt = '33' * 32
    conn.execute('INSERT INTO users (username,password_hash,salt,role,created_at) VALUES (?,?,?,?,?)',
                 ('admin', _legacy('admin', legacy_salt), legacy_salt, 'admin', 't'))
    conn.execute('INSERT INTO users (username,password_hash,salt,role,created_at) VALUES (?,?,?,?,?)',
                 ('legacy-svc', _legacy('legacy-svc', viewer_salt), viewer_salt, 'viewer', 't'))
    conn.execute('INSERT INTO users (username,password_hash,salt,role,created_at) VALUES (?,?,?,?,?)',
                 ('keeper', _legacy('different-password', strong_salt), strong_salt, 'viewer', 't'))
    conn.commit(); conn.close()
    result = _run_main_import(tmp_path, AUTOCURE_PROFILE='production',
                              AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!')
    assert result.returncode == 0, result.stderr
    assert 'PROFILE=production' in result.stdout
    assert 'admin:admin:False' in result.stdout and 'legacy-svc:viewer:True' in result.stdout
    assert 'keeper:viewer:False' in result.stdout
    # Check old admin/admin fails and new password works; legacy uid/uid disabled.
    manager = AuthManager(db, profile='production')
    assert manager.verify_user('admin', 'admin') is None
    assert manager.verify_user('admin', 'Strong bootstrap pass 123!').username == 'admin'
    assert manager.verify_user('legacy-svc', 'legacy-svc') is None


def test_production_bootstrap_creates_absent_admin_clears_sessions_and_retains_old_identity(tmp_path):
    manager = AuthManager(tmp_path / 'auth.db', profile='production')
    assert manager.list_users() == []
    manager.ensure_production_bootstrap('admin', 'Strong bootstrap pass 123!')
    admin = manager.verify_user('admin', 'Strong bootstrap pass 123!')
    assert admin and admin.role == 'admin'
    token = manager.create_session(admin)
    manager.ensure_production_bootstrap('admin', 'Rotated bootstrap pass 456!')
    assert manager.get_session(token) is None
    assert manager.verify_user('admin', 'Strong bootstrap pass 123!') is None
    assert manager.verify_user('admin', 'Rotated bootstrap pass 456!').role == 'admin'
    manager.ensure_production_bootstrap('rootadmin', 'Another bootstrap pass 789!')
    old = manager.verify_user('admin', 'Rotated bootstrap pass 456!')
    assert old and old.role == 'admin' and old.disabled is False
    assert manager.verify_user('rootadmin', 'Another bootstrap pass 789!').role == 'admin'
    stripped = AuthManager(tmp_path / 'stripped.db', profile='production')
    stripped.ensure_production_bootstrap('  root-admin  ', ' Strong bootstrap pass 123! ')
    assert stripped.get_user_by_username('root-admin').role == 'admin'
    assert stripped.get_user_by_username('  root-admin  ') is None
    assert stripped.verify_user('root-admin', ' Strong bootstrap pass 123! ').username == 'root-admin'
    assert stripped.verify_user('root-admin', 'Strong bootstrap pass 123!') is None
    with open(ROOT / 'src/database/schema.sql', encoding='utf-8') as stream:
        schema = stream.read()
    block = schema.split('CREATE TABLE IF NOT EXISTS auth_users', 1)[1].split(');', 1)[0]
    assert 'disabled BOOLEAN NOT NULL DEFAULT FALSE' in block


def test_sqlite_constructor_no_seed_in_production_and_seed_in_trusted_local(tmp_path):
    production = AuthManager(tmp_path / 'prod.db', profile='production')
    assert production.list_users() == []
    trusted = AuthManager(tmp_path / 'local.db', profile='trusted-local')
    assert trusted.verify_user('admin', 'admin').username == 'admin'
    bad_path = tmp_path / 'missing' / 'auth.db'
    with pytest.raises(ValueError, match='Invalid auth profile'):
        AuthManager(bad_path, profile='bogus')
    assert not bad_path.parent.exists()
    with pytest.raises(ValueError, match='Invalid auth profile'):
        AuthManager(bad_path, profile=123)
    assert not bad_path.parent.exists()


def test_sqlite_migration_and_disabled_row_compatibility(tmp_path):
    import sqlite3
    db = tmp_path / 'auth.db'
    conn = sqlite3.connect(db)
    conn.execute('CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, '
                 'password_hash TEXT NOT NULL, salt TEXT NOT NULL, role TEXT NOT NULL DEFAULT \'admin\', '
                 'created_at TEXT NOT NULL)')
    salt = '44' * 32
    conn.execute('INSERT INTO users (username,password_hash,salt,role,created_at) VALUES (?,?,?,?,?)',
                 ('old-viewer', _legacy('old-viewer', salt), salt, 'viewer', 't'))
    conn.commit(); conn.close()
    manager = AuthManager(db, profile='trusted-local')
    user = manager.get_user_by_username('old-viewer')
    assert user.disabled is False and manager.verify_user('old-viewer', 'old-viewer')
    with manager._conn() as c:
        c.execute('UPDATE users SET disabled=1 WHERE username=?', ('old-viewer',)); c.commit()
    assert manager.verify_user('old-viewer', 'old-viewer') is None
    assert manager.get_user_by_username('old-viewer').disabled is True
    assert next(u for u in manager.list_users() if u.username == 'old-viewer').disabled is True


class _FakePgConn:
    def __init__(self, script):
        self.script = script
        self.queries = []
        self.sessions = {}
        self.users = {}
        if script.get('user_row') and script['user_row'].get('username'):
            self.users[script['user_row']['username']] = dict(script['user_row'])
        for username, row in script.get('users', {}).items():
            self.users[username] = dict(row)
        self.autocommit = True
        self.closed = False

    def close(self):
        self.closed = True

    def cursor(self, cursor_factory=None):
        return _FakePgCursor(self, cursor_factory is not None)


class _FakePgCursor:
    def __init__(self, conn, dict_cursor):
        self.conn = conn
        self.dict_cursor = dict_cursor
        self.rowcount = 0
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.conn.queries.append((sql, params))
        self.rowcount = 0
        self._rows = []
        script = self.conn.script
        if sql.startswith('SELECT pg_advisory_lock') or sql.startswith('SELECT pg_advisory_unlock'):
            return
        if sql.startswith('CREATE TABLE') or sql.startswith('ALTER TABLE'):
            self._rows = []
        elif sql.startswith('SELECT COUNT'):
            self._rows = [(script.get('count', 0),)]
        elif sql.startswith('SELECT id FROM auth_users WHERE username'):
            self._rows = [script['bootstrap_id']] if 'bootstrap_id' in script else []
        elif sql.startswith('SELECT id, username, password_hash, salt'):
            rows = []
            for item in script.get('legacy_rows', []):
                username = item['username'] if isinstance(item, dict) else item[1]
                user = self.conn.users.get(username)
                if user is not None and user.get('disabled'):
                    continue
                rows.append(item)
            self._rows = rows
        elif sql.startswith('SELECT * FROM auth_users WHERE username'):
            username = params[0] if params else None
            row = self.conn.users.get(username)
            if row is None and 'user_row' in script:
                candidate = script['user_row']
                if not params or candidate.get('username') == username:
                    row = candidate
            self._rows = [dict(row)] if row else []
        elif sql.startswith('SELECT username FROM auth_users WHERE id'):
            user_id = params[0] if params else None
            row = next((r for r in self.conn.users.values() if r.get('id') == user_id), None)
            self._rows = [(row['username'],)] if row else []
        elif sql.startswith('INSERT INTO auth_users'):
            username = params[0]
            self.conn.users[username] = {
                'id': len(self.conn.users) + 1, 'username': username,
                'password_hash': params[1], 'salt': params[2], 'role': 'admin',
                'created_at': params[-1], 'disabled': False,
            }
            self.rowcount = 1
        elif sql.startswith('UPDATE auth_users SET password_hash'):
            username = params[-1]
            if username in self.conn.users:
                self.conn.users[username].update({
                    'password_hash': params[0], 'salt': params[1], 'role': 'admin',
                    'disabled': False,
                })
            self.rowcount = 1
        elif sql.startswith('UPDATE auth_users SET disabled'):
            user_id = params[0]
            for row in self.conn.users.values():
                if row.get('id') == user_id:
                    row['disabled'] = True
            self.rowcount = 1
        elif sql.startswith('UPDATE auth_users'):
            self.rowcount = 1
        elif sql.startswith('INSERT INTO auth_sessions'):
            self.conn.sessions[params[0]] = (params[1], params[2])
            self.rowcount = 1
        elif sql.startswith('SELECT username, expires_at FROM auth_sessions'):
            row = self.conn.sessions.get(params[0])
            self._rows = [{'username': row[0], 'expires_at': row[1]}] if row else []
        elif sql.startswith('DELETE FROM auth_sessions WHERE expires_at'):
            now = params[0]
            expired = [h for h, (_, exp) in self.conn.sessions.items() if exp <= now]
            for h in expired:
                self.conn.sessions.pop(h, None)
            self.rowcount = len(expired)
        elif sql.startswith('DELETE FROM auth_sessions WHERE token_hash'):
            self.rowcount = 1 if self.conn.sessions.pop(params[0], None) is not None else 0
        elif sql.startswith('SELECT token_hash FROM auth_sessions WHERE username'):
            self._rows = [(h,) for h, (u, _) in self.conn.sessions.items() if u == params[0]]
        elif sql.startswith('DELETE FROM auth_sessions WHERE username'):
            keys = [h for h, (u, _) in self.conn.sessions.items() if u == params[0]]
            for h in keys:
                self.conn.sessions.pop(h, None)
            self.rowcount = len(keys)
        elif sql.startswith('DELETE FROM auth_sessions'):
            self.rowcount = len(self.conn.sessions)
            self.conn.sessions.clear()
        elif sql.startswith('DELETE FROM auth_users'):
            self.rowcount = 1

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


def _fake_pg(monkeypatch, script, profile='production'):
    from database import pg_auth
    cfg = SimpleNamespace(host='h', port=5432, database='d', user='u', password='p', type='postgres')
    monkeypatch.setattr(pg_auth, 'get_config', lambda: SimpleNamespace(database=cfg, profile=profile))
    conn = _FakePgConn(script)
    monkeypatch.setattr(pg_auth.psycopg2, 'connect', lambda **kw: conn)
    return pg_auth, conn


def test_pg_production_no_seed_trusted_seed_and_constructor_profile(monkeypatch):
    from database import pg_auth
    monkeypatch.setattr(pg_auth.PgAuthManager, '_ensure_schema', lambda self: None)
    monkeypatch.setattr(pg_auth.PgAuthManager, '_initialize_storage',
                        lambda self: (self._ensure_schema(), self._seed_admin()))
    monkeypatch.setattr(pg_auth, 'get_config',
                        lambda: SimpleNamespace(database=SimpleNamespace(host='h', port=1, database='d',
                                                                         user='u', password='p'),
                                                profile='production'))
    called = {'connect': False}
    def connect(**kwargs):
        called['connect'] = True
        raise AssertionError('production constructor should not seed/connect for seed')
    monkeypatch.setattr(pg_auth.psycopg2, 'connect', connect)
    manager = pg_auth.PgAuthManager(profile='production')
    assert manager.profile == 'production' and not called['connect']

    # Trusted-local seed path reaches create_user after COUNT(*) == 0.
    seed_conn = _FakePgConn({'count': 0})
    monkeypatch.setattr(pg_auth.psycopg2, 'connect', lambda **kw: seed_conn)
    created = []
    monkeypatch.setattr(pg_auth.PgAuthManager, 'create_user',
                        lambda self, username, password, role='admin': created.append((username, password, role)))
    local = pg_auth.PgAuthManager(profile='trusted-local')
    assert created == [('admin', 'admin', 'admin')]

    monkeypatch.setattr(pg_auth, 'get_config', lambda: (_ for _ in ()).throw(AssertionError('should not read config')))
    with pytest.raises(ValueError, match='Invalid auth profile'):
        pg_auth.PgAuthManager(profile='bogus')


def test_pg_bootstrap_migration_and_disabled_verify(monkeypatch):
    legacy_salt = '55' * 32
    legacy_hash = _legacy('legacy-svc', legacy_salt)
    script = {
        'legacy_rows': [{'id': 2, 'username': 'legacy-svc', 'password_hash': legacy_hash,
                         'salt': legacy_salt}],
        'users': {
            'pg-user': {'id': 7, 'username': 'pg-user', 'password_hash': '00' * 32, 'salt': '11' * 32,
                        'role': 'viewer', 'created_at': 't', 'disabled': True},
            'pg-active': {'id': 8, 'username': 'pg-active', 'password_hash': '22' * 32, 'salt': '33' * 32,
                          'role': 'viewer', 'created_at': 't', 'disabled': False},
            'legacy-svc': {'id': 2, 'username': 'legacy-svc', 'password_hash': legacy_hash,
                           'salt': legacy_salt, 'role': 'viewer', 'created_at': 't', 'disabled': False},
        },
    }
    pg_auth, conn = _fake_pg(monkeypatch, script)
    monkeypatch.setattr(pg_auth.PgAuthManager, '_seed_admin', lambda self: None)
    manager = pg_auth.PgAuthManager(profile='production')
    assert manager.verify_user('pg-user', 'anything') is None
    assert manager.get_user_by_username('pg-user').disabled is True

    disabled_user = pg_auth.User(id=7, username='pg-user', role='viewer', created_at='t')
    disabled_session = manager.create_session(disabled_user)
    assert manager.get_session(disabled_session) is None
    active_user = pg_auth.User(id=8, username='pg-active', role='viewer', created_at='t')
    active_session = manager.create_session(active_user)
    loaded = manager.get_session(active_session)
    assert loaded is not None and loaded is not active_user
    assert (loaded.username, loaded.role) == ('pg-active', 'viewer')
    legacy_user = pg_auth.User(id=2, username='legacy-svc', role='viewer', created_at='t')
    legacy_session = manager.create_session(legacy_user)
    assert manager.get_session(legacy_session).username == 'legacy-svc'
    admin_pre_session = manager.create_session(
        pg_auth.User(id=1, username='admin', role='admin', created_at='t'))

    manager.ensure_production_bootstrap(' admin ', ' Strong bootstrap pass 123! ')
    assert manager.get_session(admin_pre_session) is None
    assert manager.get_session(legacy_session) is None
    assert manager.get_session(active_session).username == 'pg-active'
    sqls = [sql for sql, _ in conn.queries]
    assert any(sql.startswith('ALTER TABLE auth_users ADD COLUMN IF NOT EXISTS disabled') for sql in sqls)
    assert any('CREATE TABLE IF NOT EXISTS auth_sessions' in sql for sql in sqls)
    assert any(sql == "SELECT pg_advisory_lock(hashtext('autocure_auth_schema'))" for sql in sqls)
    assert any(sql == "SELECT pg_advisory_unlock(hashtext('autocure_auth_schema'))" for sql in sqls)
    select = next((sql, params) for sql, params in conn.queries
                  if sql.startswith('SELECT * FROM auth_users WHERE username = %s')
                  and params == ('admin',))
    insert = next((sql, params) for sql, params in conn.queries if sql.startswith('INSERT INTO auth_users'))
    scan = next((sql, params) for sql, params in conn.queries
                if sql.startswith('SELECT id, username, password_hash, salt FROM auth_users WHERE username != %s'))
    assert select[1] == ('admin',) and insert[1][0] == 'admin' and scan[1] == ('admin',)
    assert 'disabled = FALSE' in scan[0]
    assert 'disabled' in insert[0]
    assert verify_password(' Strong bootstrap pass 123! ', insert[1][1], insert[1][2])[0]
    assert not verify_password('Strong bootstrap pass 123!', insert[1][1], insert[1][2])[0]
    assert any(sql.startswith('UPDATE auth_users SET disabled=TRUE WHERE id=%s') for sql in sqls)
    update = next((sql, params) for sql, params in conn.queries
                  if sql.startswith('UPDATE auth_users SET disabled=TRUE'))
    assert update[1] == (2,)
    revoked = [params[0] for sql, params in conn.queries
               if sql.startswith('DELETE FROM auth_sessions WHERE username = %s')]
    assert 'admin' in revoked and 'legacy-svc' in revoked
    assert 'pg-active' not in revoked
    assert conn.autocommit is True

    admin_session = manager.create_session(
        pg_auth.User(id=1, username='admin', role='admin', created_at='t'))
    manager.ensure_production_bootstrap('  admin  ', 'Rotated bootstrap pass 456!')
    assert manager.get_session(admin_session) is None
    assert manager.get_session(active_session).username == 'pg-active'
    rotation = next((sql, params) for sql, params in conn.queries
                    if sql.startswith('UPDATE auth_users SET password_hash=%s'))
    assert rotation[1][2] == 'admin'
    # A no-op second worker startup keeps live sessions and does not rewrite rows.
    admin_session2 = manager.create_session(
        pg_auth.User(id=1, username='admin', role='admin', created_at='t'))
    before_updates = [sql for sql, _ in conn.queries
                      if sql.startswith('UPDATE auth_users SET password_hash=%s')]
    before_deletes = [params for sql, params in conn.queries
                      if sql.startswith('DELETE FROM auth_sessions WHERE username = %s')]
    manager.ensure_production_bootstrap('admin', 'Rotated bootstrap pass 456!')
    assert manager.get_session(admin_session2).username == 'admin'
    assert manager.get_session(active_session).username == 'pg-active'
    assert [sql for sql, _ in conn.queries
            if sql.startswith('UPDATE auth_users SET password_hash=%s')] == before_updates
    assert [params for sql, params in conn.queries
            if sql.startswith('DELETE FROM auth_sessions WHERE username = %s')] == before_deletes
    # Invalid bootstrap input is rejected before DB work and never echoed.
    before = len(conn.queries)
    with pytest.raises(ValueError, match='Invalid bootstrap credentials') as exc:
        manager.ensure_production_bootstrap('admin', 'short')
    assert 'short' not in str(exc.value) and len(conn.queries) == before


def test_get_auth_manager_profile_cache_and_mse(monkeypatch):
    import auth
    class FakeManager:
        def __init__(self, profile=None, **kw):
            self.profile = profile
    monkeypatch.setattr(auth, 'AuthManager', FakeManager)
    monkeypatch.setattr(auth, 'get_config',
                        lambda: SimpleNamespace(database=SimpleNamespace(type='sqlite'), profile='trusted-local'))
    monkeypatch.setattr(auth, '_mgr', None)
    first = auth.get_auth_manager()
    assert first.profile == 'trusted-local' and auth.get_auth_manager(' trusted-local ') is first
    with pytest.raises(ValueError, match='profile mismatch'):
        auth.get_auth_manager('production')
    with pytest.raises(ValueError, match='Invalid auth profile'):
        auth.get_auth_manager(123)
    monkeypatch.setattr(auth, '_mgr', None)
    with pytest.raises(ValueError, match='Invalid auth profile'):
        auth.get_auth_manager('bogus')


def test_registration_auto_viewer_and_signup_profile_behavior(offline_server, monkeypatch):
    main, github, repo = offline_server
    from database import token_store
    monkeypatch.setattr(token_store, '_token_store', token_store.TokenStore(repo.parent / 'tokens-h2a.db'))
    monkeypatch.setattr(main, 'PROFILE', 'production')
    monkeypatch.setattr(main, 'COOKIE_SECURE', False)
    call = main._auth
    with TestClient(main.app) as client:
        signup_page = client.get('/signup')
        assert signup_page.status_code == 404 and client.cookies.get('csrf_token')
        assert client.post('/signup', data={'username': 'someone', 'password': 'password'}).status_code == 404
        login_page = client.get('/login')
        assert login_page.status_code == 200
        csrf = client.cookies.get('csrf_token')
        assert csrf and 'name="csrf_token"' in login_page.text
        logged_in = client.post('/login', data={
            'username': 'admin', 'password': 'admin', 'csrf_token': csrf,
        }, follow_redirects=False)
        assert logged_in.status_code == 302, logged_in.text
        response = client.post('/api/v1/register', headers={'X-CSRF-Token': csrf}, json={
            'user_id': 'prod-svc', 'repo_url': 'https://github.com/test/repo',
            'repo_token': '', 'base_branch': 'main',
        })
        assert response.status_code == 200, response.text
    assert call.get_user_by_username('prod-svc') is None
    monkeypatch.setattr(main, 'PROFILE', 'trusted-local')
    monkeypatch.setattr(main, 'COOKIE_SECURE', False)
    main.user_registrations.pop('prod-svc', None)
    main._registration_owners.pop('prod-svc', None)
    with TestClient(main.app) as client:
        response = client.post('/api/v1/register', json={
            'user_id': 'local-svc', 'repo_url': 'https://github.com/test/repo',
            'repo_token': '', 'base_branch': 'main',
        })
        assert response.status_code == 200, response.text
    assert call.get_user_by_username('local-svc') is not None
    main._auth.delete_user(call.get_user_by_username('local-svc').id)
    for uid in ('prod-svc', 'local-svc'):
        main.user_registrations.pop(uid, None)
        main._registration_owners.pop(uid, None)


def test_partial_bootstrap_failure_during_legacy_scan_leaves_partial_state_and_no_listener(tmp_path):
    import subprocess
    import sys
    root = tmp_path / 'data'
    db = root / 'data' / 'auth.db'
    seeded = AuthManager(db, profile='trusted-local')
    assert seeded.verify_user('admin', 'admin') is not None
    seeded.create_user('legacy', 'legacy', role='viewer')
    marker = tmp_path / 'listener-started'
    code = (
        "import runpy, sys, uvicorn; from pathlib import Path; "
        "sys.path.insert(0, str(Path.cwd()/'src')); import auth; "
        "real = auth.AuthManager._conn\n"
        "class FailOnDisable:\n"
        "    def __init__(self, inner): self.inner = inner\n"
        "    def executescript(self, script): return self.inner.executescript(script)\n"
        "    def execute(self, sql, *args):\n"
        "        if sql.startswith('UPDATE users SET disabled=1'):\n"
        "            raise RuntimeError('simulated scan failure')\n"
        "        return self.inner.execute(sql, *args)\n"
        "    def commit(self): return self.inner.commit()\n"
        "    def close(self): return self.inner.close()\n"
        "auth.AuthManager._conn = lambda self: FailOnDisable(real(self))\n"
        f"uvicorn.run = lambda *a, **k: Path({str(marker)!r}).write_text('started')\n"
        "runpy.run_path(str(Path.cwd()/'src'/'main.py'), run_name='__main__')"
    )
    env = _clean_env(AUTOCURE_DATA_ROOT=str(root), DB_TYPE='sqlite', AI_PROVIDER='mock',
                     AUTOCURE_PROFILE='production', AUTOCURE_TOKEN_KEY=TEST_TOKEN_KEY,
                     AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!')
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert 'AutoCure bootstrap error: RuntimeError' in result.stderr
    assert 'simulated scan failure' not in result.stderr
    assert 'Strong bootstrap pass 123!' not in result.stderr
    assert not marker.exists()
    repaired = AuthManager(db, profile='production')
    assert repaired.verify_user('admin', 'admin') is None
    assert repaired.verify_user('admin', 'Strong bootstrap pass 123!').role == 'admin'
    legacy = repaired.verify_user('legacy', 'legacy')
    assert legacy is not None and legacy.disabled is False


def test_partial_bootstrap_failure_leaves_recoverable_partial_state(tmp_path):
    manager = AuthManager(tmp_path / 'auth.db', profile='trusted-local')
    manager.create_user('legacy', 'legacy', role='viewer')
    manager.create_user('admin2', 'bad-old-password', role='viewer')
    real_conn = manager._conn
    class FailOnDisable:
        def __init__(self, inner):
            self.inner = inner
        def execute(self, sql, *args):
            if sql.startswith('UPDATE users SET disabled=1'):
                raise RuntimeError('simulated scan failure')
            return self.inner.execute(sql, *args)
        def commit(self):
            return self.inner.commit()
        def close(self):
            return self.inner.close()
    manager._conn = lambda: FailOnDisable(real_conn())
    with pytest.raises(RuntimeError, match='scan failure'):
        manager.ensure_production_bootstrap('admin', 'Strong bootstrap pass 123!')
    repaired = AuthManager(tmp_path / 'auth.db', profile='production')
    assert repaired.verify_user('admin', 'admin') is None
    assert repaired.verify_user('admin', 'Strong bootstrap pass 123!').username == 'admin'
    assert repaired.get_user_by_username('legacy').disabled is False
    assert repaired.get_user_by_username('admin2').disabled is False


def test_conftest_scrub_preserves_autocure_ws_and_forces_trusted_local(tmp_path):
    import subprocess
    import sys
    probe = (
        "import importlib.util, os\n"
        f"spec = importlib.util.spec_from_file_location('h2a_conftest_probe', "
        f"{str(ROOT / 'tests' / 'conftest.py')!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "assert os.environ['AUTOCURE_PROFILE'] == 'trusted-local'\n"
        "assert os.environ['AUTOCURE_WS'] == 'ws://127.0.0.1/ws/logs/demo'\n"
        "assert os.environ['AUTOCURE_WS_URL'] == 'ws://127.0.0.1/ws/logs/demo-url'\n"
        "assert not any(value == 'conftest-secret-sentinel' for value in os.environ.values())\n"
        "removed = {'AUTOCURE_BIND_NON_LOOPBACK', 'AUTOCURE_TRUSTED_LOCAL_CONTAINER',\n"
        "           'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME', 'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD'}\n"
        "assert not [key for key in os.environ if key.upper() in removed]\n"
        "assert [key for key in os.environ if key.upper() == 'AUTOCURE_PROFILE'] == ['AUTOCURE_PROFILE']\n"
        "module._root.cleanup()\n"
    )
    env = _clean_env()
    env.update({
        'AUTOCURE_PROFILE': 'production',
        'Autocure_Bind_Non_Loopback': '1',
        'aUtOcUrE_TrUsTeD_LoCaL_CoNtAiNeR': '1',
        'autocure_bootstrap_admin_username': 'bad',
        'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD': 'conftest-secret-sentinel',
        'AUTOCURE_WS': 'ws://127.0.0.1/ws/logs/demo',
        'AUTOCURE_WS_URL': 'ws://127.0.0.1/ws/logs/demo-url',
    })
    result = subprocess.run([sys.executable, '-I', '-B', '-c', probe], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_integration_serve_profile_default_and_production_rejection(tmp_path, monkeypatch):
    from integration import serve
    base = tmp_path.resolve()
    control = base / 'control'
    data_root = base / 'app'
    for key in H2A_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('GIT_ALLOW_PROTOCOL', 'file')
    monkeypatch.setenv('AI_PROVIDER', 'mock')
    monkeypatch.setenv('ENABLE_EMAIL_NOTIFICATIONS', 'false')
    monkeypatch.setenv('PYTHON_DOTENV_DISABLED', '1')
    monkeypatch.setenv('AUTOCURE_DATA_ROOT', str(data_root))
    monkeypatch.setattr(serve.sys, 'path', list(serve.sys.path))

    class ListenerTrap(Exception):
        pass

    calls = []
    def trap_socket(*args, **kwargs):
        calls.append((args, kwargs))
        raise ListenerTrap()
    monkeypatch.setattr(serve, 'socket', SimpleNamespace(socket=trap_socket))

    monkeypatch.setenv('AUTOCURE_PROFILE', 'production')
    with pytest.raises(RuntimeError, match='Integration server requires trusted-local profile'):
        serve.serve(control)
    assert os.environ['AUTOCURE_PROFILE'] == 'production' and calls == []
    monkeypatch.delenv('AUTOCURE_PROFILE', raising=False)
    with pytest.raises(ListenerTrap):
        serve.serve(control)
    assert os.environ['AUTOCURE_PROFILE'] == 'trusted-local' and len(calls) == 1
