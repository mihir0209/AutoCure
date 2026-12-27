"""H3 token encryption, key management and migration tests."""

import base64
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import SystemConfig, load_config
from database import pg_token_store, token_store
from database.pg_token_store import PgTokenStore
from database.token_store import TokenStore
from token_crypto import (
    TOKEN_CIPHER_PREFIX, TokenCipher, TokenCryptoError, load_or_create_key_file,
    resolve_cipher, validate_fernet_key,
)


ROOT = Path(__file__).resolve().parents[1]
KEY1 = base64.urlsafe_b64encode(b"1" * 32).decode("ascii")
KEY2 = base64.urlsafe_b64encode(b"2" * 32).decode("ascii")
KEY3 = base64.urlsafe_b64encode(b"3" * 32).decode("ascii")
H3_KEYS = {'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS', 'AUTOCURE_PROFILE',
           'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD'}


def _clean_env(**values):
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in H3_KEYS and key.upper() not in {
               'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE',
               'AUTOCURE_BIND_NON_LOOPBACK', 'AUTOCURE_TRUSTED_LOCAL_CONTAINER',
               'AUTOCURE_BOOTSTRAP_ADMIN_USERNAME'}}
    env.update(PYTHON_DOTENV_DISABLED='1', PYTHONDONTWRITEBYTECODE='1', **values)
    return env


def _lazy_config(profile='trusted-local', token_key='', previous='', logs_path='logs'):
    return SimpleNamespace(profile=profile, token_key=token_key,
                           token_key_previous=previous, logs_path=logs_path)


def test_key_validation_cipher_and_rotation():
    assert validate_fernet_key(f'  {KEY1}\n') == KEY1
    for bad in ('', '   ', 'not-a-key', None, 123, KEY1[:-2]):
        with pytest.raises(TokenCryptoError) as exc:
            validate_fernet_key(bad)
        assert str(bad) not in str(exc.value) or bad in ('', '   ')
    cipher = TokenCipher(KEY1, [KEY1, KEY2, KEY2, KEY3])
    first = cipher.encrypt('secret-token')
    second = cipher.encrypt('secret-token')
    assert first.startswith(TOKEN_CIPHER_PREFIX) and second.startswith(TOKEN_CIPHER_PREFIX)
    assert first != second
    assert cipher.encrypt('') == '' and cipher.encrypt(None) == ''
    assert cipher.decrypt(first) == 'secret-token'
    assert TokenCipher.is_encrypted(first) and not TokenCipher.is_encrypted('plain')
    with pytest.raises(TokenCryptoError, match='Token decryption failed'):
        cipher.decrypt(first[:-1] + ('A' if first[-1] != 'A' else 'B'))
    with pytest.raises(TokenCryptoError, match='Token decryption failed'):
        TokenCipher(KEY3).decrypt(first)
    with pytest.raises(TokenCryptoError, match='Unsupported token format'):
        cipher.decrypt('plain')
    rotated = TokenCipher(KEY2, [KEY1])
    assert rotated.decrypt(first) == 'secret-token'
    new_value = rotated.encrypt('rotated')
    assert TokenCipher(KEY2).decrypt(new_value) == 'rotated'
    with pytest.raises(TokenCryptoError):
        TokenCipher(KEY1).decrypt(new_value)
    with pytest.raises(TokenCryptoError) as exc:
        TokenCipher(KEY1).encrypt(123)
    assert '123' not in str(exc.value)


def test_key_file_creation_atomic_race_and_cleanup(tmp_path, monkeypatch):
    path = tmp_path / 'state' / 'token.key'
    key = load_or_create_key_file(path)
    assert path.exists() and validate_fernet_key(key) == key
    if os.name != 'nt':
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
    assert load_or_create_key_file(path) == key
    bad = tmp_path / 'bad.key'
    bad.write_text('not-a-key\n', encoding='ascii')
    with pytest.raises(TokenCryptoError, match='invalid') as exc:
        load_or_create_key_file(bad)
    assert 'not-a-key' not in str(exc.value)
    # Interleaved creator: link publishes winner key and raises FileExistsError.
    race = tmp_path / 'race' / 'token.key'
    real_link = os.link

    def racing_link(src, dst, *args, **kwargs):
        Path(dst).write_text(KEY3 + '\n', encoding='ascii')
        raise FileExistsError

    monkeypatch.setattr('token_crypto.os.link', racing_link)
    assert load_or_create_key_file(race) == KEY3
    monkeypatch.setattr('token_crypto.os.link', real_link)
    # Failed create cleans temp/final files and raises generic error.
    fail = tmp_path / 'fail' / 'token.key'
    monkeypatch.setattr('token_crypto.os.fsync', lambda fd: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(TokenCryptoError, match='invalid'):
        load_or_create_key_file(fail)
    assert not fail.exists()
    assert not list(fail.parent.glob('.token.key.*')) if fail.parent.exists() else True
    monkeypatch.undo()
    # Existing file permissions are restricted best-effort.
    existing = tmp_path / 'existing.key'
    existing.write_text(KEY1 + '\n', encoding='ascii')
    if os.name != 'nt':
        os.chmod(existing, 0o644)
        assert load_or_create_key_file(existing) == KEY1
        assert stat.S_IMODE(existing.stat().st_mode) & 0o077 == 0


def test_resolve_cipher_rules_and_lazy_validation(tmp_path):
    with pytest.raises(ValueError, match='Invalid token profile'):
        resolve_cipher('staging', '', '', tmp_path / 'a.key')
    with pytest.raises(TokenCryptoError, match='required in production'):
        resolve_cipher('production', '', '', tmp_path / 'a.key')
    with pytest.raises(TokenCryptoError, match='required in production'):
        resolve_cipher('production', '', 'bad-previous', tmp_path / 'a.key')
    assert not (tmp_path / 'a.key').exists()
    with pytest.raises(TokenCryptoError, match='Invalid token encryption key'):
        resolve_cipher('trusted-local', '   ', '', tmp_path / 'a.key')
    assert not (tmp_path / 'a.key').exists()
    with pytest.raises(TokenCryptoError, match='Invalid token encryption key'):
        resolve_cipher('trusted-local', '', 'bad-previous', tmp_path / 'a.key')
    assert not (tmp_path / 'a.key').exists()
    with pytest.raises(TokenCryptoError, match='Invalid token encryption key'):
        resolve_cipher('trusted-local', '', '   ', tmp_path / 'a.key')
    assert not (tmp_path / 'a.key').exists()
    explicit = resolve_cipher('production', KEY1, f'{KEY2},{KEY2}', tmp_path / 'unused.key')
    assert explicit.decrypt(explicit.encrypt('value')) == 'value'
    assert not (tmp_path / 'unused.key').exists()
    generated_path = tmp_path / 'generated.key'
    generated = resolve_cipher('trusted-local', '', '', generated_path)
    assert generated_path.exists()
    value = generated.encrypt('local')
    assert resolve_cipher('trusted-local', '', '', generated_path).decrypt(value) == 'local'


def test_config_keys_secret_fields_and_startup_guards(tmp_path, monkeypatch):
    for key in ('AUTOCURE_PROFILE', 'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE',
                'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS',
                'AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AUTOCURE_DATA_ROOT', str(tmp_path / 'data'))
    with pytest.raises(ValueError, match='AUTOCURE_TOKEN_KEY is required in production'):
        load_config()
    monkeypatch.setenv('AUTOCURE_PROFILE', 'trusted-local')
    local = load_config()
    assert local.token_key == '' and local.token_key_previous == ''
    monkeypatch.setenv('AUTOCURE_TOKEN_KEY', KEY1)
    monkeypatch.setenv('AUTOCURE_TOKEN_KEY_PREVIOUS', f' {KEY2}, {KEY2}, {KEY3} ')
    configured = load_config()
    assert configured.token_key == KEY1
    assert configured.token_key_previous == f'{KEY2},{KEY3}'
    rendered = f'{configured!r} {configured}'
    assert KEY1 not in rendered and KEY2 not in rendered and KEY3 not in rendered
    assert KEY1 not in repr(SystemConfig()) and KEY1 not in str(SystemConfig())
    for bad in ('   ', 'not-a-key'):
        monkeypatch.setenv('AUTOCURE_TOKEN_KEY', bad)
        with pytest.raises(ValueError, match='Invalid token encryption key') as exc:
            load_config()
        assert bad not in str(exc.value) or bad.strip() == ''
    monkeypatch.setenv('AUTOCURE_TOKEN_KEY', KEY1)
    monkeypatch.setenv('AUTOCURE_TOKEN_KEY_PREVIOUS', 'bad-previous')
    with pytest.raises(ValueError, match='Invalid token encryption key') as exc:
        load_config()
    assert 'bad-previous' not in str(exc.value)
    code = (
        "import sys; from pathlib import Path; "
        "sys.path.insert(0, str(Path.cwd() / 'src')); import main"
    )
    for extra in ({}, {'AUTOCURE_TOKEN_KEY': 'invalid-key-value'}):
        root = tmp_path / ('startup-' + str(len(list(tmp_path.iterdir()))))
        env = _clean_env(AUTOCURE_DATA_ROOT=str(root), DB_TYPE='sqlite', AI_PROVIDER='mock',
                         AUTOCURE_PROFILE='production',
                         AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!', **extra)
        result = subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=60)
        assert result.returncode == 1 and 'AutoCure configuration error:' in result.stderr
        assert 'Traceback' not in result.stderr and 'invalid-key-value' not in result.stderr
        assert not root.exists() and not list(tmp_path.glob('startup-*'))
    for extra in ({'AUTOCURE_PROFILE': 'production'},
                  {'AUTOCURE_PROFILE': 'production', 'AUTOCURE_TOKEN_KEY': 'bad-quickstart-key'}):
        cwd = tmp_path / 'quickstart'
        cwd.mkdir(exist_ok=True)
        env = _clean_env(AUTOCURE_DATA_ROOT=str(cwd / 'out'), DB_TYPE='sqlite', AI_PROVIDER='mock',
                         AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!', **extra)
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'quickstart.py'), '--check'],
                                cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 1 and 'Cannot load configuration:' in result.stderr
        assert 'Traceback' not in result.stderr and 'bad-quickstart-key' not in result.stderr
        assert not list(cwd.iterdir())


def test_key_file_fallback_cleanup(tmp_path, monkeypatch):
    import errno
    fail = tmp_path / 'fallback' / 'token.key'
    monkeypatch.setattr('token_crypto.os.link',
                        lambda *a, **k: (_ for _ in ()).throw(OSError(errno.ENOTSUP, 'no links')))
    calls = {'n': 0}
    real_fsync = os.fsync

    def failing_second_fsync(fd):
        calls['n'] += 1
        if calls['n'] >= 2:
            raise OSError('disk full')
        return real_fsync(fd)

    monkeypatch.setattr('token_crypto.os.fsync', failing_second_fsync)
    with pytest.raises(TokenCryptoError, match='invalid'):
        load_or_create_key_file(fail)
    assert not fail.exists()
    assert fail.parent.exists() and not list(fail.parent.iterdir())


def test_store_rotation_and_startup_fail_closed(tmp_path):
    db = tmp_path / 'rotate.db'
    TokenStore(db, profile='trusted-local', cipher=TokenCipher(KEY1)).save_registration(
        'svc', repo_token='old-secret')
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("INSERT INTO registrations (user_id, repo_token) VALUES (?, ?)",
                     ('legacy', base64.b64encode(b'legacy-secret').decode()))
        conn.commit()
    rotated = TokenStore(db, profile='trusted-local', cipher=TokenCipher(KEY2, [KEY1]))
    assert rotated.get_registration('svc')['repo_token'] == 'old-secret'
    assert rotated.get_registration('legacy')['repo_token'] == 'legacy-secret'
    with closing(sqlite3.connect(db)) as conn:
        raw_svc = conn.execute("SELECT repo_token FROM registrations WHERE user_id='svc'").fetchone()[0]
        raw_legacy = conn.execute("SELECT repo_token FROM registrations WHERE user_id='legacy'").fetchone()[0]
    assert raw_svc.startswith(TOKEN_CIPHER_PREFIX) and raw_legacy.startswith(TOKEN_CIPHER_PREFIX)
    assert TokenCipher(KEY1).decrypt(raw_svc) == 'old-secret'
    assert TokenCipher(KEY2).decrypt(raw_legacy) == 'legacy-secret'
    # Production startup fails closed on wrong-key ciphertext without leaking secrets.
    root = tmp_path / 'app'
    (root / 'data').mkdir(parents=True)
    TokenStore(root / 'data' / 'tokens.db', profile='production',
               cipher=TokenCipher(KEY1)).save_registration('svc', repo_token='hidden-token-value')
    code = (
        "import sys; from pathlib import Path; "
        "sys.path.insert(0, str(Path.cwd() / 'src')); import main; "
        "from fastapi.testclient import TestClient; "
        "TestClient(main.app).__enter__(); print('STARTED')"
    )
    env = _clean_env(AUTOCURE_DATA_ROOT=str(root), DB_TYPE='sqlite', AI_PROVIDER='mock',
                     AUTOCURE_PROFILE='production', AUTOCURE_TOKEN_KEY=KEY2,
                     AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!')
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=ROOT, env=env,
                            capture_output=True, text=True, encoding='utf-8', errors='replace',
                            timeout=60)
    assert result.returncode != 0 and 'STARTED' not in result.stdout
    assert 'Token decryption failed' in result.stderr
    assert 'hidden-token-value' not in result.stderr and KEY1 not in result.stderr and KEY2 not in result.stderr


def test_sqlite_encryption_migration_and_fail_closed(tmp_path):
    db = tmp_path / 'tokens.db'
    cipher = TokenCipher(KEY1)
    store = TokenStore(db, profile='trusted-local', cipher=cipher)
    store.save_registration('svc', repo_token='ghp_plain_secret')
    with closing(sqlite3.connect(db)) as conn:
        raw = conn.execute('SELECT repo_token FROM registrations WHERE user_id=?', ('svc',)).fetchone()[0]
    assert raw.startswith(TOKEN_CIPHER_PREFIX)
    assert 'ghp_plain_secret' not in raw
    assert base64.b64encode(b'ghp_plain_secret').decode() not in raw
    assert store.get_registration('svc')['repo_token'] == 'ghp_plain_secret'
    assert store.get_all_registrations()['svc']['repo_token'] == 'ghp_plain_secret'
    assert store.get_registrations_by_owner('')['svc']['repo_token'] == 'ghp_plain_secret'
    store.save_registration('empty', repo_token='')
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute('SELECT repo_token FROM registrations WHERE user_id=?', ('empty',)).fetchone()[0] == ''
    assert store.get_registration('empty')['repo_token'] == ''
    assert store.get_registration('missing') is None
    assert store.count() == 2
    # Legacy Base64 migration with update+commit before return.
    legacy_store = TokenStore(tmp_path / 'legacy.db', profile='trusted-local', cipher=cipher)
    with closing(sqlite3.connect(tmp_path / 'legacy.db')) as conn:
        conn.execute("INSERT INTO registrations (user_id, repo_token, owner) VALUES (?, ?, ?)",
                     ('legacy', base64.b64encode(b'legacy_secret').decode(), 'alice'))
        conn.commit()
    assert legacy_store.get_registration('legacy')['repo_token'] == 'legacy_secret'
    with closing(sqlite3.connect(tmp_path / 'legacy.db')) as conn:
        migrated = conn.execute('SELECT repo_token FROM registrations WHERE user_id=?', ('legacy',)).fetchone()[0]
    assert migrated.startswith(TOKEN_CIPHER_PREFIX)
    assert legacy_store.get_registrations_by_owner('alice')['legacy']['repo_token'] == 'legacy_secret'
    # Wrong key/tamper/corrupt fail closed.
    with pytest.raises(TokenCryptoError):
        TokenStore(db, profile='trusted-local', cipher=TokenCipher(KEY2)).get_all_registrations()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE registrations SET repo_token=? WHERE user_id=?", (TOKEN_CIPHER_PREFIX + 'garbage', 'svc'))
        conn.commit()
    with pytest.raises(TokenCryptoError, match='Token decryption failed'):
        store.get_registration('svc')
    with pytest.raises(TokenCryptoError):
        store.get_all_registrations()
    # Migration update failure must not return plaintext.
    failing = TokenStore(tmp_path / 'fail.db', profile='trusted-local', cipher=cipher)
    with closing(sqlite3.connect(tmp_path / 'fail.db')) as conn:
        conn.execute("INSERT INTO registrations (user_id, repo_token) VALUES (?, ?)",
                     ('fail', base64.b64encode(b'no_return').decode()))
        conn.commit()
    real_conn = failing._conn

    class FailingConn:
        def __init__(self, inner):
            self.inner = inner
        def __getattr__(self, name):
            return getattr(self.inner, name)
        def execute(self, sql, *args):
            if sql.startswith('UPDATE registrations SET repo_token'):
                raise RuntimeError('migration update failed')
            return self.inner.execute(sql, *args)
        def close(self):
            self.inner.close()

    failing._conn = lambda: FailingConn(real_conn())
    with pytest.raises(RuntimeError, match='migration update failed'):
        failing.get_registration('fail')


def test_sqlite_lazy_key_file_and_profile_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(token_store, 'get_config',
                        lambda: _lazy_config('trusted-local', '', '', str(tmp_path / 'logs')))
    db = tmp_path / 'lazy' / 'tokens.db'
    db.parent.mkdir()
    store = TokenStore(db, profile='trusted-local')
    assert store.count() == 0
    store.save_registration('empty', repo_token='')
    assert store.get_registration('empty')['repo_token'] == ''
    assert not (db.parent / 'token.key').exists()
    store.save_registration('svc', repo_token='secret')
    key_path = db.parent / 'token.key'
    assert key_path.exists()
    raw = closing(sqlite3.connect(db)).__enter__().execute(
        'SELECT repo_token FROM registrations WHERE user_id=?', ('svc',)).fetchone()[0]
    assert raw.startswith(TOKEN_CIPHER_PREFIX)
    reopened = TokenStore(db, profile='trusted-local')
    assert reopened.get_registration('svc')['repo_token'] == 'secret'
    bad_parent = tmp_path / 'never-created'
    with pytest.raises(ValueError, match='Invalid token profile'):
        TokenStore(bad_parent / 'tokens.db', profile='staging')
    assert not bad_parent.exists()
    monkeypatch.setattr(token_store, 'get_config',
                        lambda: _lazy_config('production', '', '', str(tmp_path / 'logs')))
    prod = TokenStore(tmp_path / 'prod.db', profile='production')
    with pytest.raises(TokenCryptoError, match='required in production'):
        prod.save_registration('svc', repo_token='secret')


class _FakePgCursor:
    def __init__(self, conn):
        self.conn = conn
        self.one = None
        self.many = []
        self.rowcount = 0
        self._fail_update = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        sql = sql.strip()
        self.conn.queries.append((sql, params))
        if sql.startswith('CREATE TABLE') or sql.startswith('ALTER TABLE'):
            return
        if sql.startswith('INSERT INTO token_registrations'):
            uid, email, url, token, branch, notify, owner, created = params
            self.conn.rows[uid] = {
                'user_id': uid, 'email': email, 'repo_url': url, 'repo_token': token,
                'base_branch': branch, 'notification_email': notify, 'owner': owner,
                'created_at': created or 'now',
            }
            return
        if sql.startswith('SELECT * FROM token_registrations WHERE user_id = %s'):
            row = self.conn.rows.get(params[0])
            self.one = dict(row) if row else None
            return
        if sql.startswith('SELECT * FROM token_registrations WHERE owner = %s'):
            self.many = [dict(r) for r in self.conn.rows.values() if r.get('owner') == params[0]]
            return
        if sql.startswith('SELECT * FROM token_registrations'):
            self.many = [dict(r) for r in self.conn.rows.values()]
            return
        if sql.startswith('UPDATE token_registrations SET repo_token'):
            if self._fail_update:
                raise RuntimeError('pg migration failed')
            self.conn.rows[params[1]]['repo_token'] = params[0]
            return
        if sql.startswith('DELETE FROM token_registrations'):
            self.rowcount = 1 if self.conn.rows.pop(params[0], None) else 0
            return
        if sql.startswith('SELECT COUNT(*) FROM token_registrations'):
            self.one = (len(self.conn.rows),)
            return

    def fetchone(self):
        return self.one

    def fetchall(self):
        return self.many


class _FakePgConn:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []
        self.autocommit = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self, cursor_factory=None):
        return _FakePgCursor(self)

    def close(self):
        pass


def test_pg_store_encryption_migration_owner_and_lazy(monkeypatch, tmp_path):
    rows = {}
    fake = _FakePgConn(rows)
    cfg = SimpleNamespace(host='db', port=5432, database='name', user='user', password='pw')
    monkeypatch.setattr(pg_token_store.psycopg2, 'connect', lambda **kwargs: fake)
    monkeypatch.setattr(pg_token_store, 'get_config',
                        lambda: SimpleNamespace(database=cfg, profile='trusted-local',
                                                token_key='', token_key_previous='',
                                                logs_path=str(tmp_path / 'logs')))
    store = PgTokenStore(profile='trusted-local', cipher=TokenCipher(KEY1))
    store.save_registration('svc', repo_token='pg-secret', owner='owner1')
    saved = rows['svc']['repo_token']
    assert saved.startswith(TOKEN_CIPHER_PREFIX) and 'pg-secret' not in saved
    insert_query = next(q for q in fake.queries if q[0].startswith('INSERT INTO token_registrations'))
    assert insert_query[1][3].startswith(TOKEN_CIPHER_PREFIX)
    assert store.get_registration('svc')['repo_token'] == 'pg-secret'
    assert store.get_all_registrations()['svc']['repo_token'] == 'pg-secret'
    assert store.get_registrations_by_owner('owner1')['svc']['repo_token'] == 'pg-secret'
    store.save_registration('empty', repo_token='')
    assert store.get_registration('empty')['repo_token'] == ''
    assert store.count() == 2
    # Legacy migration uses same cursor update and all readers decrypt.
    rows['legacy'] = {'user_id': 'legacy', 'repo_token': base64.b64encode(b'old-pg').decode(),
                      'owner': 'owner1'}
    assert store.get_registration('legacy')['repo_token'] == 'old-pg'
    assert rows['legacy']['repo_token'].startswith(TOKEN_CIPHER_PREFIX)
    update = [q for q in fake.queries if q[0].startswith('UPDATE token_registrations SET repo_token')
              and q[1][1] == 'legacy']
    assert update and update[-1][1][0].startswith(TOKEN_CIPHER_PREFIX)
    rows['legacy2'] = {'user_id': 'legacy2', 'repo_token': base64.b64encode(b'old2').decode(),
                       'owner': 'owner2'}
    assert store.get_registrations_by_owner('owner2')['legacy2']['repo_token'] == 'old2'
    rows['legacy3'] = {'user_id': 'legacy3', 'repo_token': base64.b64encode(b'old3').decode(),
                       'owner': 'owner3'}
    assert store.get_all_registrations()['legacy3']['repo_token'] == 'old3'
    with pytest.raises(TokenCryptoError):
        PgTokenStore(profile='trusted-local', cipher=TokenCipher(KEY2)).get_registration('svc')
    rows['svc']['repo_token'] = TOKEN_CIPHER_PREFIX + 'garbage'
    with pytest.raises(TokenCryptoError):
        store.get_registration('svc')
    # Update failure raises without returning token.
    rows['fail'] = {'user_id': 'fail', 'repo_token': base64.b64encode(b'fail').decode(), 'owner': ''}
    original_cursor = fake.cursor

    def failing_cursor(cursor_factory=None):
        cursor = original_cursor(cursor_factory)
        cursor._fail_update = True
        return cursor
    fake.cursor = failing_cursor
    with pytest.raises(RuntimeError, match='pg migration failed'):
        store.get_registration('fail')
    fake.cursor = original_cursor
    # Invalid profile before schema/connect.
    monkeypatch.setattr(pg_token_store.psycopg2, 'connect',
                        lambda **kwargs: (_ for _ in ()).throw(AssertionError('connected')))
    with pytest.raises(ValueError, match='Invalid token profile'):
        PgTokenStore(profile='staging')
    # Minimal SimpleNamespace config: count/empty rows need no cipher or key file.
    monkeypatch.setattr(pg_token_store.psycopg2, 'connect', lambda **kwargs: fake)
    monkeypatch.setattr(pg_token_store, 'get_config', lambda: SimpleNamespace(database=cfg))
    rows.clear()
    lazy = PgTokenStore()
    assert lazy.count() == 0
    lazy.save_registration('empty', repo_token='')
    assert lazy.get_registration('empty')['repo_token'] == ''
    assert not (tmp_path / 'data' / 'token.key').exists()
    monkeypatch.setattr(pg_token_store, 'get_config',
                        lambda: SimpleNamespace(database=cfg, profile='trusted-local',
                                                token_key='', token_key_previous='',
                                                logs_path=str(tmp_path / 'pglogs')))
    lazy2 = PgTokenStore()
    lazy2.save_registration('enc', repo_token='pg-lazy')
    assert (tmp_path / 'data' / 'token.key').exists()
    monkeypatch.setattr(pg_token_store, 'get_config',
                        lambda: SimpleNamespace(database=cfg, profile='production',
                                                token_key='', token_key_previous='',
                                                logs_path=str(tmp_path / 'pglogs')))
    with pytest.raises(TokenCryptoError, match='required in production'):
        PgTokenStore().save_registration('prod', repo_token='secret')


def test_env_scrub_helpers_remove_token_keys(tmp_path):
    child = __import__('scripts.verify', fromlist=['_child_environment'])._child_environment(tmp_path)
    assert child['AUTOCURE_PROFILE'] == 'trusted-local'
    assert not {k.upper() for k in child} & {'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS'}
