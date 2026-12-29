"""H7 cross-worker registration events, reconciliation and checkout maintenance."""

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from database import token_store as token_store_module
from database.token_store import TokenStore
from utils.models import RepositoryInfo, UserRegistration


REG = dict(user_id='durable', repo_url='https://github.com/example/durable',
           repo_token='offline-placeholder', created_at='2026-01-01T10:00:00+00:00',
           base_branch='main', owner='admin')


class FakeLockRedis:
    def __init__(self):
        self.locks = {}
        self.ttls = {}
        self.calls = []
        self.publishes = []
        self.set_error = None
        self.publish_error = None

    async def set(self, key, value, nx=False, ex=None):
        self.calls.append(('set', key, value, nx, ex))
        if self.set_error:
            raise self.set_error
        if nx and key in self.locks:
            return False
        self.locks[key] = value
        self.ttls[key] = int(ex) if ex is not None else None
        return True

    async def eval(self, script, numkeys, key, owner, *args):
        self.calls.append(('eval', script, key, owner, args))
        if self.locks.get(key) != owner:
            return 0
        if 'expire' in script:
            self.ttls[key] = int(args[0])
            return 1
        if 'del' in script:
            self.locks.pop(key, None)
            self.ttls.pop(key, None)
            return 1
        return 0

    async def exists(self, key):
        return 1 if key in self.locks else 0

    async def publish(self, channel, data):
        if self.publish_error:
            raise self.publish_error
        self.publishes.append((channel, json.loads(data)))
        return 1


class FakeServiceSocket:
    def __init__(self):
        self.closed = []

    async def close(self, code=None, reason=None):
        self.closed.append(code)


async def _wait_until(predicate, timeout=5.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        await asyncio.sleep(interval)
    raise AssertionError('condition was not met')


def _sqlite_create_store(tmp_path):
    return TokenStore(tmp_path / 'tokens.db', profile='trusted-local')


def test_token_store_create_registration_sqlite_conflict_and_encryption(tmp_path):
    store = _sqlite_create_store(tmp_path)
    assert store.create_registration(
        'svc', email='owner@example.invalid', repo_url='https://github.com/a/b',
        repo_token='ghp_secret_value', base_branch='main', notification_email='n@example.invalid',
        owner='alice', created_at='2026-01-01T10:00:00+00:00') is True
    first = store.get_registration('svc')
    assert first['repo_token'] == 'ghp_secret_value'
    assert first['owner'] == 'alice'
    assert first['created_at'] == '2026-01-01T10:00:00+00:00'
    raw = sqlite3.connect(store.db_path).execute(
        'SELECT repo_token FROM registrations WHERE user_id=?', ('svc',)).fetchone()[0]
    assert raw != 'ghp_secret_value' and raw.startswith('enc:v1:')
    duplicate = store.create_registration(
        'svc', email='other@example.invalid', repo_url='https://github.com/c/d',
        repo_token='other-secret', owner='mallory', created_at='2026-02-01T00:00:00+00:00')
    assert duplicate is False
    assert store.get_registration('svc') == first
    # save_registration remains an upsert for existing callers.
    store.save_registration('svc', repo_token='rotated', owner='alice',
                            created_at='2030-01-01T00:00:00+00:00')
    updated = store.get_registration('svc')
    assert updated['repo_token'] == 'rotated' and updated['created_at'] == first['created_at']


def test_pg_token_store_create_registration_parity(monkeypatch):
    from cryptography.fernet import Fernet
    from database.pg_token_store import PgTokenStore
    from token_crypto import TokenCipher
    statements = []
    results = [('svc',), None]

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            statements.append((sql, params))

        def fetchone(self):
            return results.pop(0)

    class Connection:
        autocommit = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self, *args, **kwargs):
            return Cursor()

        def close(self):
            pass

    import database.pg_token_store as pg_token_module
    monkeypatch.setattr(pg_token_module.psycopg2, 'connect', lambda **kwargs: Connection())
    store = object.__new__(PgTokenStore)
    store._connection = dict(host='h', port=1, dbname='d', user='u', password='p')
    cipher = TokenCipher(Fernet.generate_key().decode())
    store._cipher = cipher
    assert store.create_registration('svc', repo_token='secret', owner='alice') is True
    assert store.create_registration('svc', repo_token='other', owner='mallory') is False
    sql, params = statements[0]
    assert 'ON CONFLICT (user_id) DO NOTHING' in sql and 'RETURNING user_id' in sql
    assert 'DO UPDATE' not in sql
    assert params[0] == 'svc' and params[3].startswith('enc:v1:') and params[6] == 'alice'
    assert cipher.decrypt(params[3]) == 'secret'
    assert statements[1][1][0] == 'svc'


@pytest.mark.asyncio
async def test_registration_events_publish_on_create_delete_without_secrets(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    store = main.get_token_store()
    redis = FakeLockRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: redis)
    monkeypatch.setattr(github, 'prepare_checkout', AsyncMock(return_value=RepositoryInfo(
        user_id='event-svc', repo_url='https://github.com/example/event-svc',
        local_path=str(Path(main.config.logs_path)), current_branch='main')))
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        stale_socket = FakeServiceSocket()
        main.manager.websockets['event-svc'] = stale_socket
        main.manager.log_buffers['event-svc'] = ['stale']
        main.manager._has_errors['event-svc'] = True
        reg = dict(REG, user_id='event-svc',
                   repo_url='https://github.com/example/event-svc')
        def registration_events():
            return [envelope for _channel, envelope in redis.publishes
                    if envelope.get('kind') == 'registration']

        response = await http.post('/api/v1/register', json=reg)
        assert response.status_code == 200
        assert stale_socket.closed and 'event-svc' not in main.manager.websockets
        assert 'event-svc' not in main.manager.log_buffers
        assert 'event-svc' not in main.manager._has_errors
        await _wait_until(lambda: len(registration_events()) >= 1)
        envelopes = registration_events()
        assert envelopes[-1] == {'origin': main.WORKER_ORIGIN, 'kind': 'registration',
                                  'payload': {'action': 'upsert', 'user_id': 'event-svc'}}
        serialized = json.dumps(envelopes[-1])
        assert reg['repo_token'] not in serialized and reg['repo_url'] not in serialized

        before = len(registration_events())
        duplicate = await http.post('/api/v1/register', json=reg)
        assert duplicate.status_code == 409
        assert len(registration_events()) == before

        # Simulate a worker that missed the upsert: authoritative insert still conflicts.
        old_token = main.user_registrations['event-svc']
        main.user_registrations.pop('event-svc', None)
        main.user_repos.pop('event-svc', None)
        again = await http.post('/api/v1/register', json=dict(
            reg, repo_token='different-secret', base_branch='other'))
        assert again.status_code == 409
        assert store.get_registration('event-svc')['repo_token'] == reg['repo_token']
        assert main.user_registrations.get('event-svc') is None
        assert len(registration_events()) == before

        delete = await http.delete('/api/v1/user/event-svc')
        assert delete.status_code == 200
        await _wait_until(lambda: len(registration_events()) >= before + 1)
        envelope = registration_events()[-1]
        assert envelope['kind'] == 'registration'
        assert envelope['payload'] == {'action': 'delete', 'user_id': 'event-svc'}
        assert old_token is not None and 'event-svc' not in main.user_registrations
        assert store.get_registration('event-svc') is None
        missing = await http.delete('/api/v1/user/event-svc')
        assert missing.status_code == 404
        assert len(registration_events()) == before + 1

        with patch.object(store, 'create_registration', side_effect=OSError('disk full')):
            failed = await http.post('/api/v1/register', json=dict(
                REG, user_id='event-fail',
                repo_url='https://github.com/example/event-fail'))
        assert failed.status_code == 503
        assert len(registration_events()) == before + 1
        with patch.object(store, 'delete_registration', side_effect=OSError('down')):
            failed_delete = await http.delete('/api/v1/user/event-fail')
        assert failed_delete.status_code == 503
        assert len(registration_events()) == before + 1
    store.delete_registration('event-svc')
    store.delete_registration('event-fail')


@pytest.mark.asyncio
async def test_remote_registration_upsert_metadata_delete_and_socket_cleanup(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    store = main.get_token_store()
    scheduled = []
    monkeypatch.setattr(main, '_schedule_checkout_attach',
                        lambda reg, **kwargs: scheduled.append(reg))
    uid = 'remote-svc'
    store.create_registration(
        uid, email='old@example.invalid', repo_url='https://github.com/example/remote',
        repo_token='secret-one', base_branch='main', owner='alice',
        created_at='2026-01-01T10:00:00+00:00')
    await main._apply_remote_event('registration', {'action': 'upsert', 'user_id': uid})
    first = main.user_registrations[uid]
    assert first.repo_url == 'https://github.com/example/remote'
    assert first.repo_token == 'secret-one'
    assert main._registration_owners[uid] == 'alice'
    assert scheduled and scheduled[-1] is first

    # Unchanged authoritative sync is idempotent.
    scheduled.clear()
    changed, socket = await main._sync_registration_from_store(uid)
    assert changed is False and socket is None and main.user_registrations[uid] is first
    assert scheduled == []

    # Metadata-only update preserves repo mapping/socket/log buffers, replaces identity.
    repo = RepositoryInfo(user_id=uid, repo_url=first.repo_url, base_branch='main',
                          local_path='C:/checkout', current_branch='main')
    main.user_repos[uid] = repo
    service_socket = FakeServiceSocket()
    main.manager.websockets[uid] = service_socket
    main.manager.log_buffers[uid] = [object()]
    main.manager._has_errors[uid] = True
    scheduled.clear()
    store.save_registration(uid, email='new@example.invalid', repo_url=first.repo_url,
                            repo_token='secret-two', base_branch='main', owner='bob',
                            created_at=first.created_at.isoformat())
    await main._apply_remote_event('registration', {'action': 'upsert', 'user_id': uid})
    second = main.user_registrations[uid]
    assert second is not first and second.repo_token == 'secret-two'
    assert main._registration_owners[uid] == 'bob'
    assert main.user_repos.get(uid) is repo
    assert service_socket.closed == [] and uid in main.manager.log_buffers
    assert scheduled == []
    store.delete_registration(uid)
    main.user_registrations.pop(uid, None)
    main._registration_owners.pop(uid, None)
    main.user_repos.pop(uid, None)
    main.manager.websockets.pop(uid, None)
    main.manager.log_buffers.pop(uid, None)
    main.manager._has_errors.pop(uid, None)


@pytest.mark.asyncio
async def test_metadata_only_update_without_repo_clears_failure_and_reschedules(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    store = main.get_token_store()
    scheduled = []
    monkeypatch.setattr(main, '_schedule_checkout_attach',
                        lambda reg, **kwargs: scheduled.append(reg))
    uid = 'meta-resched'
    store.create_registration(
        uid, email='old@example.invalid', repo_url='https://github.com/example/meta',
        repo_token='secret-one', base_branch='main', owner='alice',
        created_at='2026-01-01T10:00:00+00:00')
    await main._apply_remote_event('registration', {'action': 'upsert', 'user_id': uid})
    first = main.user_registrations[uid]
    scheduled.clear()
    main._record_checkout_failure(uid, first)
    main._record_checkout_failure(uid, first)
    assert main._checkout_attach_failures[uid]['registration'] is first
    socket = FakeServiceSocket()
    main.manager.websockets[uid] = socket
    main.manager.log_buffers[uid] = [object()]

    store.save_registration(uid, email='new@example.invalid', repo_url=first.repo_url,
                            repo_token='secret-two', base_branch='main', owner='alice',
                            created_at=first.created_at.isoformat())
    await main._apply_remote_event('registration', {'action': 'upsert', 'user_id': uid})
    second = main.user_registrations[uid]
    assert second is not first and second.repo_token == 'secret-two'
    assert uid not in main._checkout_attach_failures
    assert scheduled == [second]
    assert socket.closed == [] and uid in main.manager.log_buffers
    store.delete_registration(uid)
    main.user_registrations.pop(uid, None)
    main._registration_owners.pop(uid, None)
    main.manager.websockets.pop(uid, None)
    main.manager.log_buffers.pop(uid, None)


@pytest.mark.asyncio
async def test_changed_upsert_delete_and_same_url_reregistration_clear_socket_logs(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    store = main.get_token_store()
    monkeypatch.setattr(main, '_schedule_checkout_attach', lambda *a, **k: None)
    uid = 'replace-svc'
    store.create_registration(
        uid, repo_url='https://github.com/example/one', repo_token='secret-a',
        base_branch='main', owner='alice', created_at='2026-01-01T10:00:00+00:00')
    await main._apply_remote_event('registration', {'action': 'upsert', 'user_id': uid})
    first = main.user_registrations[uid]
    main.user_repos[uid] = RepositoryInfo(
        user_id=uid, repo_url=first.repo_url, base_branch='main',
        local_path='C:/old', current_branch='main')
    socket = FakeServiceSocket()
    main.manager.websockets[uid] = socket
    main.manager.log_buffers[uid] = [object()]
    main.manager._has_errors[uid] = True

    # URL change creates new lifecycle and closes the old service socket.
    store.delete_registration(uid)
    store.create_registration(
        uid, repo_url='https://github.com/example/two', repo_token='secret-b',
        base_branch='main', owner='alice', created_at='2026-01-01T10:00:00+00:00')
    await main._apply_remote_event('registration', {'action': 'upsert', 'user_id': uid})
    assert main.user_registrations[uid] is not first
    assert uid not in main.user_repos
    assert uid not in main.manager.log_buffers and uid not in main.manager._has_errors
    assert socket.closed and uid not in main.manager.websockets

    # Same URL/base re-registration with a new created_at is a new lifecycle too.
    main.user_repos[uid] = RepositoryInfo(
        user_id=uid, repo_url='https://github.com/example/two', base_branch='main',
        local_path='C:/old2', current_branch='main')
    socket2 = FakeServiceSocket()
    main.manager.websockets[uid] = socket2
    main.manager.log_buffers[uid] = [object()]
    store.delete_registration(uid)
    store.create_registration(
        uid, repo_url='https://github.com/example/two', repo_token='secret-c',
        base_branch='main', owner='alice', created_at='2026-02-01T10:00:00+00:00')
    await main._apply_remote_event('registration', {'action': 'upsert', 'user_id': uid})
    assert uid not in main.user_repos and uid not in main.manager.log_buffers
    assert socket2.closed and uid not in main.manager.websockets

    # Delete event removes local row/maps and closes socket; no files are removed.
    main.manager.log_buffers[uid] = [object()]
    main.manager._has_errors[uid] = True
    main.user_repos[uid] = RepositoryInfo(
        user_id=uid, repo_url='https://github.com/example/two', base_branch='main',
        local_path='C:/old3', current_branch='main')
    socket3 = FakeServiceSocket()
    main.manager.websockets[uid] = socket3
    store.delete_registration(uid)
    await main._apply_remote_event('registration', {'action': 'delete', 'user_id': uid})
    assert uid not in main.user_registrations and uid not in main._registration_owners
    assert uid not in main.user_repos and uid not in main.manager.log_buffers
    assert socket3.closed

    # Delete event with no local row still clears stale logs and service socket.
    main.manager.log_buffers[uid] = [object()]
    main.manager._has_errors[uid] = True
    socket4 = FakeServiceSocket()
    main.manager.websockets[uid] = socket4
    await main._apply_remote_event('registration', {'action': 'delete', 'user_id': uid})
    assert uid not in main.manager.log_buffers and uid not in main.manager._has_errors
    assert socket4.closed and uid not in main.manager.websockets

    # Delete event for a re-registered row applies the authoritative upsert.
    store.create_registration(
        uid, repo_url='https://github.com/example/three', repo_token='secret-d',
        base_branch='main', owner='alice', created_at='2026-01-01T10:00:00+00:00')
    await main._apply_remote_event('registration', {'action': 'delete', 'user_id': uid})
    assert main.user_registrations[uid].repo_url == 'https://github.com/example/three'
    store.delete_registration(uid)
    main.user_registrations.pop(uid, None)
    main._registration_owners.pop(uid, None)
    main.user_repos.pop(uid, None)
    main.manager.log_buffers.pop(uid, None)
    main.manager._has_errors.pop(uid, None)


@pytest.mark.asyncio
async def test_registration_sync_read_error_malformed_and_secret_safe_logs(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    store = main.get_token_store()
    warnings = []
    monkeypatch.setattr(main.logger, 'warning',
                        lambda message, *args, **kwargs: warnings.append(
                            message % args if args else str(message)))
    uid = 'bad-row'
    local = UserRegistration(user_id=uid, repo_url='https://github.com/example/keep',
                             repo_token='keep-secret')
    main.user_registrations[uid] = local
    main._registration_owners[uid] = 'alice'

    # Invalid event payload logs no input secret and leaves state unchanged.
    await main._apply_remote_event('registration', {
        'action': 'upsert', 'user_id': 'bad id secret-value'})
    assert main.user_registrations[uid] is local
    assert all('secret-value' not in item for item in warnings)

    # Store read exceptions propagate and never remove the local registration.
    with patch.object(store, 'get_registration', side_effect=RuntimeError('boom secret')):
        with pytest.raises(RuntimeError):
            await main._sync_registration_from_store(uid)
    assert main.user_registrations[uid] is local

    # Corrupt encrypted token causes a bounded class-only snapshot warning.
    store.save_registration(uid, repo_url='https://github.com/example/keep',
                            repo_token='token-secret', owner='alice',
                            created_at='2026-01-01T10:00:00+00:00')
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE registrations SET repo_token='enc:v1:corrupt-value' "
                     "WHERE user_id=?", (uid,))
        conn.commit()
    warnings.clear()
    await main._reconcile_registrations()
    assert main.user_registrations[uid] is local
    assert warnings and 'TokenCryptoError' in warnings[-1]
    assert 'token-secret' not in warnings[-1] and 'github.com' not in warnings[-1]

    # Malformed post-read row: validation warning is field/class-only.
    with patch.object(store, 'get_registration',
                      return_value={'user_id': uid, 'repo_url': 'https://github.com/example/keep',
                                    'repo_token': 'secret-value', 'created_at': 'not-a-date'}):
        changed, socket = await main._sync_registration_from_store(uid)
    assert changed is False and socket is None and main.user_registrations[uid] is local
    assert warnings and 'ValidationError' in warnings[-1]
    assert 'secret-value' not in warnings[-1] and 'github.com' not in warnings[-1]
    store.delete_registration(uid)
    main.user_registrations.pop(uid, None)
    main._registration_owners.pop(uid, None)


@pytest.mark.asyncio
async def test_reconcile_registrations_syncs_owner_mapping_and_malformed_rows(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    store = main.get_token_store()
    scheduled = []
    monkeypatch.setattr(main, '_schedule_checkout_attach',
                        lambda reg, **kwargs: scheduled.append(reg))
    warnings = []
    monkeypatch.setattr(main.logger, 'warning',
                        lambda message, *args, **kwargs: warnings.append(
                            message % args if args else str(message)))
    store.create_registration('recon-a', repo_url='https://github.com/example/a',
                              repo_token='secret-a', owner='alice',
                              created_at='2026-01-01T10:00:00+00:00')
    store.create_registration('recon-b', repo_url='https://github.com/example/b',
                              repo_token='secret-b', owner='bob',
                              created_at='2026-01-01T10:00:00+00:00')
    main.user_registrations['recon-old'] = UserRegistration(
        user_id='recon-old', repo_url='https://github.com/example/old')
    main._registration_owners['recon-old'] = 'old-owner'
    await main._reconcile_registrations()
    assert 'recon-old' not in main.user_registrations
    assert set(main.user_registrations) >= {'recon-a', 'recon-b'}
    assert main._registration_owners['recon-a'] == 'alice'
    assert main._registration_owners['recon-b'] == 'bob'
    first_a = main.user_registrations['recon-a']
    scheduled.clear()
    # Give both repos mappings so a repeated reconciliation is fully no-op.
    main.user_repos['recon-a'] = RepositoryInfo(
        user_id='recon-a', repo_url=first_a.repo_url, local_path='C:/a',
        current_branch='main')
    main.user_repos['recon-b'] = RepositoryInfo(
        user_id='recon-b', repo_url=main.user_registrations['recon-b'].repo_url,
        local_path='C:/b', current_branch='main')
    await main._reconcile_registrations()
    assert main.user_registrations['recon-a'] is first_a
    assert scheduled == []

    # Malformed post-read row is skipped while the valid row still applies.
    valid = {'user_id': 'recon-a', 'email': '', 'repo_url': 'https://github.com/example/a',
             'repo_token': 'secret-a', 'base_branch': 'main',
             'notification_email': None, 'owner': 'alice',
             'created_at': '2026-01-01T10:00:00+00:00'}
    malformed = dict(valid, user_id='recon-bad', repo_url='https://secret.invalid/repo',
                     repo_token='super-secret-token', created_at='not-a-date')
    with patch.object(store, 'get_all_registrations',
                      return_value={'recon-a': valid, 'recon-bad': malformed}):
        warnings.clear()
        await main._reconcile_registrations()
    assert main._registration_owners['recon-a'] == 'alice'
    assert 'recon-bad' not in main.user_registrations
    assert warnings and 'ValidationError' in warnings[-1]
    assert 'super-secret-token' not in warnings[-1] and 'secret.invalid' not in warnings[-1]

    # Snapshot read error leaves all local state untouched.
    before = dict(main.user_registrations)
    with patch.object(store, 'get_all_registrations',
                      side_effect=RuntimeError('db secret down')):
        warnings.clear()
        await main._reconcile_registrations()
    assert main.user_registrations == before
    assert warnings and 'RuntimeError' in warnings[-1] and 'db secret' not in warnings[-1]
    store.delete_registration('recon-a')
    store.delete_registration('recon-b')
    for uid in ('recon-a', 'recon-b', 'recon-old'):
        main.user_registrations.pop(uid, None)
        main._registration_owners.pop(uid, None)
        main.user_repos.pop(uid, None)


@pytest.mark.asyncio
async def test_reconcile_and_local_mutations_are_serialized(offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    store = main.get_token_store()
    monkeypatch.setattr(main, '_schedule_checkout_attach', lambda *a, **k: None)
    store.create_registration('serial-a', repo_url='https://github.com/example/serial',
                              repo_token='secret', owner='alice',
                              created_at='2026-01-01T10:00:00+00:00')
    uid = 'serial-new'
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        lock = main._registration_lock()
        # Hold the state lock externally; reconcile and local create both wait.
        await lock.acquire()
        try:
            reconcile_task = asyncio.create_task(main._reconcile_registrations())
            await asyncio.sleep(0.01)
            reg = dict(REG, user_id=uid, repo_url='https://github.com/example/serial-two')
            register_task = asyncio.create_task(http.post('/api/v1/register', json=reg))
            await asyncio.sleep(0.02)
            assert not reconcile_task.done() and not register_task.done()
        finally:
            lock.release()
        reconcile_task_result, register_response = await asyncio.gather(
            reconcile_task, register_task)
        assert reconcile_task_result is None and register_response.status_code == 200
        # The concurrent create was not removed by the older reconciliation.
        assert 'serial-a' in main.user_registrations
        assert uid in main.user_registrations
        assert main.user_registrations[uid].repo_url == reg['repo_url']
        assert store.get_registration(uid)['repo_url'] == reg['repo_url']

        # Delete + reconcile race: whichever wins, final state is consistent.
        await lock.acquire()
        try:
            reconcile_task = asyncio.create_task(main._reconcile_registrations())
            delete_task = asyncio.create_task(http.delete(f'/api/v1/user/{uid}'))
            await asyncio.sleep(0.02)
        finally:
            lock.release()
        await asyncio.gather(reconcile_task, delete_task)
        assert uid not in main.user_registrations and store.get_registration(uid) is None
    for cleanup_uid in ('serial-a', uid):
        store.delete_registration(cleanup_uid)
        main.user_registrations.pop(cleanup_uid, None)
        main._registration_owners.pop(cleanup_uid, None)
        main.user_repos.pop(cleanup_uid, None)


@pytest.mark.asyncio
async def test_startup_registration_loop_snapshot_survives_concurrent_event(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    store = main.get_token_store()
    store.create_registration('startup-a', repo_url='https://github.com/example/a',
                              repo_token='secret-a', owner='alice',
                              created_at='2026-01-01T10:00:00+00:00')
    store.create_registration('startup-b', repo_url='https://github.com/example/b',
                              repo_token='secret-b', owner='alice',
                              created_at='2026-01-01T10:00:00+00:00')
    started = asyncio.Event()
    release = asyncio.Event()
    original_attach = main._initial_checkout_attach

    async def blocking_attach(registration, **kwargs):
        if registration.user_id == 'startup-a':
            started.set()
            await asyncio.wait_for(release.wait(), timeout=5)
        return await original_attach(registration, **kwargs)

    monkeypatch.setattr(main, '_initial_checkout_attach', blocking_attach)
    monkeypatch.setattr(main, '_schedule_checkout_attach', lambda *a, **k: None)
    async def drive():
        async with main.app.router.lifespan_context(main.app):
            await asyncio.wait_for(started.wait(), timeout=5)
            store.delete_registration('startup-b')
            await main._apply_remote_event(
                'registration', {'action': 'delete', 'user_id': 'startup-b'})
            release.set()
            await asyncio.sleep(0.05)
            assert 'startup-a' in main.user_registrations
            assert 'startup-b' not in main.user_registrations
    await asyncio.wait_for(drive(), timeout=10)
    store.delete_registration('startup-a')
    store.delete_registration('startup-b')
    main.user_registrations.pop('startup-a', None)
    main.user_registrations.pop('startup-b', None)
    main._registration_owners.pop('startup-a', None)
    main._registration_owners.pop('startup-b', None)
    main.user_repos.pop('startup-a', None)
    main.user_repos.pop('startup-b', None)


@pytest.mark.asyncio
async def test_registration_sync_loop_polls_recovers_and_handles_cancellation(monkeypatch):
    import main
    warnings = []
    monkeypatch.setattr(main.logger, 'warning',
                        lambda message, *args, **kwargs: warnings.append(
                            message % args if args else str(message)))
    monkeypatch.setattr(main, 'REGISTRATION_SYNC_SECONDS', 0.005)
    calls = {'count': 0}

    async def flaky():
        calls['count'] += 1
        if calls['count'] == 1:
            raise RuntimeError('temporary failure secret')

    monkeypatch.setattr(main, '_reconcile_registrations', flaky)
    task = asyncio.create_task(main._registration_sync_loop())
    await _wait_until(lambda: calls['count'] >= 2)
    assert not task.done()
    assert warnings and 'Registration sync failed: RuntimeError' in warnings[0]
    assert 'secret' not in warnings[0]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_lifespan_shutdown_clears_checkout_tasks_and_state(offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    entered = asyncio.Event()

    async def slow_prepare(registration):
        entered.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(github, 'prepare_checkout', slow_prepare)
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    uid = 'shutdown-svc'
    async with main.app.router.lifespan_context(main.app):
        reg = UserRegistration(user_id=uid, repo_url='https://github.com/example/shutdown',
                               repo_token='secret')
        main.user_registrations[uid] = reg
        main._registration_owners[uid] = 'alice'
        main._schedule_checkout_attach(reg)
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert uid in main._checkout_attachment_tasks
    assert main._checkout_local_locks == {} and main._checkout_holder_tasks == set()
    assert main._checkout_attach_requests == {} and main._checkout_attachment_tasks == {}
    assert main._checkout_attach_failures == {} and main._registration_state_lock is None
    main.user_registrations.pop(uid, None)
    main._registration_owners.pop(uid, None)


@pytest.mark.asyncio
async def test_checkout_lock_local_serialization_two_workers_and_renewal(monkeypatch):
    import main
    fake = FakeLockRedis()
    monkeypatch.setattr(main.config, 'workers', 2)
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_WAIT_SECONDS', 0.06)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_POLL_SECONDS', 0.01)
    monkeypatch.setattr(main, 'CHECKOUT_RENEW_SECONDS', 0.02)
    registry1, registry2 = {}, {}
    entered, release = asyncio.Event(), asyncio.Event()

    async def operation():
        entered.set()
        await release.wait()
        return 'ok'

    task1 = asyncio.create_task(main._run_checkout_operation(
        'lock-u', operation, local_locks=registry1))
    await asyncio.wait_for(entered.wait(), timeout=5)
    key = f'{main.CHECKOUT_LOCK_PREFIX}lock-u'
    assert key in fake.locks and fake.locks[key].startswith(main.WORKER_ORIGIN + ':')
    assert fake.ttls[key] == main.CHECKOUT_LOCK_TTL
    assert registry1['lock-u']['refs'] == 1 and registry1['lock-u']['lock'].locked()
    await asyncio.sleep(0.05)
    assert any(call[0] == 'eval' and 'expire' in call[1] for call in fake.calls)
    deferred = await main._run_checkout_operation(
        'lock-u', operation, local_locks=registry2)
    assert deferred is main._CHECKOUT_DEFERRED and registry2 == {}
    release.set()
    assert await task1 == 'ok'
    assert key not in fake.locks and registry1 == {}

    # Local-only serialization plus timeout deferral and pruning in one registry.
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    monkeypatch.setattr(main.config, 'workers', 1)
    registry = {}
    entered.clear()
    release.clear()
    first = asyncio.create_task(main._run_checkout_operation(
        'local-u', operation, local_locks=registry))
    await asyncio.wait_for(entered.wait(), timeout=5)
    second = await main._run_checkout_operation(
        'local-u', operation, local_locks=registry)
    assert second is main._CHECKOUT_DEFERRED
    assert registry['local-u']['refs'] == 1 and not registry['local-u']['poisoned']
    release.set()
    assert await first == 'ok'
    assert registry == {}


@pytest.mark.asyncio
async def test_checkout_lock_redis_errors_renewal_loss_and_release(monkeypatch):
    import main
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_WAIT_SECONDS', 0.05)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_POLL_SECONDS', 0.01)
    warnings = []
    monkeypatch.setattr(main.logger, 'warning',
                        lambda message, *args, **kwargs: warnings.append(
                            message % args if args else str(message)))

    # Multi-worker Redis error is fail-closed and bounded.
    fake = FakeLockRedis()
    fake.set_error = RuntimeError('redis down secret')
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    monkeypatch.setattr(main.config, 'workers', 2)
    registry = {}
    async with main._checkout_lock('err-u', local_locks=registry) as acquired:
        assert acquired is False
    assert registry == {} and warnings and 'RuntimeError' in warnings[-1]
    assert 'secret' not in warnings[-1]

    # Single-worker Redis error falls back to local lock only.
    warnings.clear()
    monkeypatch.setattr(main.config, 'workers', 1)
    async with main._checkout_lock('err-u', local_locks=registry) as acquired:
        assert acquired is True
        assert registry['err-u']['lock'].locked()
    assert registry == {}
    assert warnings and 'using local lock only' in warnings[-1]

    # Renewal False / exception / vanished key all log bounded once and never
    # leave an unowned key deletion failure.
    fake = FakeLockRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    monkeypatch.setattr(main.config, 'workers', 1)
    monkeypatch.setattr(main, 'CHECKOUT_RENEW_SECONDS', 0.01)
    for mode in ('false', 'raise', 'vanish'):
        warnings.clear()
        key = f'{main.CHECKOUT_LOCK_PREFIX}fade-u'
        if mode == 'false':
            async def failing_renew(*args, **kwargs):
                return False
        elif mode == 'raise':
            async def failing_renew(*args, **kwargs):
                raise RuntimeError('renew secret')
        else:
            async def failing_renew(*args, **kwargs):
                fake.locks.pop(key, None)
                return False
        monkeypatch.setattr(main, 'renew_lock', failing_renew)
        async with main._checkout_lock('fade-u', local_locks={}) as acquired:
            assert acquired is True
            await _wait_until(lambda: len(warnings) >= 1)
        assert any('Checkout lock renewal' in warning for warning in warnings)
        assert all('secret' not in warning for warning in warnings)
        assert len(warnings) == 1
        fake.locks.pop(key, None)

    # Normal exception releases the Redis key and prunes local entry.
    monkeypatch.setattr(main, 'renew_lock', __import__('distributed').renew_lock)
    registry = {}
    async def boom():
        raise ValueError('operation failed')
    with pytest.raises(ValueError):
        await main._run_checkout_operation('boom-u', boom, local_locks=registry)
    assert f'{main.CHECKOUT_LOCK_PREFIX}boom-u' not in fake.locks and registry == {}


@pytest.mark.asyncio
async def test_checkout_lock_cancellation_waiter_holder_and_poison(monkeypatch):
    import main
    monkeypatch.setattr(main.config, 'workers', 1)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_WAIT_SECONDS', 0.5)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_POLL_SECONDS', 0.01)

    # Caller cancellation: holder keeps lock until the fake threaded Git ends.
    fake = FakeLockRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    registry = {}
    release = threading.Event()
    started = asyncio.Event()

    async def threaded_operation():
        started.set()
        await asyncio.to_thread(release.wait, 5)
        return 'done'

    task = asyncio.create_task(main._run_checkout_operation(
        'cancel-u', threaded_operation, local_locks=registry))
    await asyncio.wait_for(started.wait(), timeout=5)
    key = f'{main.CHECKOUT_LOCK_PREFIX}cancel-u'
    assert key in fake.locks and 'cancel-u' in registry
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert key in fake.locks and 'cancel-u' in registry
    assert not registry['cancel-u']['poisoned']
    release.set()
    await _wait_until(lambda: key not in fake.locks and registry == {})

    # Holder cancellation after grant leaves Redis to TTL and poisons local entry.
    fake2 = FakeLockRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake2)
    registry2 = {}
    release2 = threading.Event()
    started2 = asyncio.Event()

    async def threaded_operation2():
        started2.set()
        await asyncio.to_thread(release2.wait, 5)
        return 'done'

    before_holder = set(main._checkout_holder_tasks)
    task2 = asyncio.create_task(main._run_checkout_operation(
        'holder-u', threaded_operation2, local_locks=registry2))
    await asyncio.wait_for(started2.wait(), timeout=5)
    holders = list(set(main._checkout_holder_tasks) - before_holder)
    assert len(holders) == 1
    holders[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await task2
    key2 = f'{main.CHECKOUT_LOCK_PREFIX}holder-u'
    assert key2 in fake2.locks
    assert registry2['holder-u']['poisoned'] is True
    assert registry2['holder-u']['refs'] == 0
    async with main._checkout_lock('holder-u', local_locks=registry2) as acquired:
        assert acquired is False
    assert 'holder-u' in registry2
    release2.set()
    await asyncio.sleep(0.02)
    registry2.clear()
    fake2.locks.clear()

    # Local-only holder cancellation also keeps a poisoned tombstone.
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    registry3 = {}
    release3 = threading.Event()
    started3 = asyncio.Event()

    async def threaded_operation3():
        started3.set()
        await asyncio.to_thread(release3.wait, 5)
        return 'done'

    before_holder = set(main._checkout_holder_tasks)
    task3 = asyncio.create_task(main._run_checkout_operation(
        'local-holder', threaded_operation3, local_locks=registry3))
    await asyncio.wait_for(started3.wait(), timeout=5)
    new_holders = list(set(main._checkout_holder_tasks) - before_holder)
    assert len(new_holders) == 1
    new_holders[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await task3
    assert registry3['local-holder']['poisoned'] is True
    release3.set()
    await asyncio.sleep(0.02)
    registry3.clear()

    # Cancellation while waiting for the local lock does not poison or prune holder.
    registry4 = {}
    entered, release4 = asyncio.Event(), asyncio.Event()

    async def hold():
        entered.set()
        await release4.wait()
        return 'held'

    before_holder = set(main._checkout_holder_tasks)
    holder_task = asyncio.create_task(main._run_checkout_operation(
        'wait-u', hold, local_locks=registry4))
    await asyncio.wait_for(entered.wait(), timeout=5)
    first_holders = list(set(main._checkout_holder_tasks) - before_holder)
    assert len(first_holders) == 1
    waiter_task = asyncio.create_task(main._run_checkout_operation(
        'wait-u', hold, local_locks=registry4))
    await asyncio.sleep(0.02)
    assert registry4['wait-u']['refs'] == 2
    all_holders = list(set(main._checkout_holder_tasks) - before_holder)
    waiter_holders = [task_obj for task_obj in all_holders if task_obj is not first_holders[0]]
    assert len(waiter_holders) == 1
    waiter_holders[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter_task
    assert registry4['wait-u']['refs'] == 1 and not registry4['wait-u']['poisoned']
    release4.set()
    assert await holder_task == 'held'
    assert registry4 == {}


@pytest.mark.asyncio
async def test_attach_identity_mismatch_and_deferred_eventual_success(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main.config, 'workers', 1)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_WAIT_SECONDS', 0.03)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_POLL_SECONDS', 0.01)
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_DEFER_SECONDS', 0.01)
    uid = 'attach-defer'
    fake = FakeLockRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    key = f'{main.CHECKOUT_LOCK_PREFIX}{uid}'
    fake.locks[key] = 'other-worker'
    reg = UserRegistration(user_id=uid, repo_url='https://github.com/example/defer',
                           repo_token='secret')
    main.user_registrations[uid] = reg
    info = RepositoryInfo(user_id=uid, repo_url=reg.repo_url,
                          local_path='C:/defer', current_branch='main')
    github.prepare_checkout = AsyncMock(return_value=info)
    assert await main._initial_checkout_attach(reg) is None
    await _wait_until(lambda: uid in main._checkout_attachment_tasks)
    await asyncio.sleep(0.05)
    assert github.prepare_checkout.await_count == 0
    assert uid not in main._checkout_attach_failures
    fake.locks.pop(key, None)
    await _wait_until(lambda: main.user_repos.get(uid) is info, timeout=5)
    assert github.prepare_checkout.await_count == 1
    assert uid not in main._checkout_attach_failures
    await _wait_until(lambda: uid not in main._checkout_attachment_tasks)

    # Remote identity mismatch never returns or touches another registration's mapping.
    reg_old = reg
    reg_new = reg.model_copy(update={'user_id': uid})
    other_repo = RepositoryInfo(user_id=uid, repo_url='https://github.com/example/other',
                                local_path='C:/other', current_branch='main')
    main.user_registrations[uid] = reg_new
    main.user_repos[uid] = other_repo
    github.prepare_checkout.reset_mock()
    assert await main._attach_registered_checkout(reg_old) is None
    assert github.prepare_checkout.await_count == 0
    assert main.user_repos[uid] is other_repo

    # Identity changed while prepare_checkout is in flight: result is discarded.
    entered, release = asyncio.Event(), asyncio.Event()
    main.user_repos.pop(uid, None)
    main.user_registrations[uid] = reg_old

    async def delayed_prepare(registration):
        entered.set()
        await release.wait()
        return other_repo

    github.prepare_checkout = AsyncMock(side_effect=delayed_prepare)
    task = asyncio.create_task(main._attach_registered_checkout(reg_old))
    await asyncio.wait_for(entered.wait(), timeout=5)
    main.user_registrations[uid] = reg_new
    release.set()
    assert await task is None
    assert uid not in main.user_repos

    # A slow old failed attempt cannot touch the replacement's retry backoff.
    main.user_registrations[uid] = reg_old
    entered_fail, release_fail = asyncio.Event(), asyncio.Event()

    async def delayed_failure(registration):
        entered_fail.set()
        await release_fail.wait()
        return None

    github.prepare_checkout = AsyncMock(side_effect=delayed_failure)
    fail_task = asyncio.create_task(main._attach_registered_checkout(reg_old))
    await asyncio.wait_for(entered_fail.wait(), timeout=5)
    main.user_registrations[uid] = reg_new
    main._record_checkout_failure(uid, reg_new)
    main._record_checkout_failure(uid, reg_new)
    before = dict(main._checkout_attach_failures[uid])
    assert before['registration'] is reg_new and before['attempts'] == 2
    release_fail.set()
    assert await fail_task is None
    after = main._checkout_attach_failures[uid]
    assert after['registration'] is reg_new and after['attempts'] == 2
    assert after['next_at'] == before['next_at']

    github.prepare_checkout = AsyncMock(return_value=info)
    main.user_registrations.pop(uid, None)
    main._registration_owners.pop(uid, None)
    main.user_repos.pop(uid, None)
    main._checkout_attach_failures.pop(uid, None)
    main._checkout_attach_requests.pop(uid, None)


@pytest.mark.asyncio
async def test_deferred_redis_fail_closed_recovers_without_consuming_attempts(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main.config, 'workers', 2)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_WAIT_SECONDS', 0.02)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_POLL_SECONDS', 0.005)
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_DEFER_SECONDS', 0.01)
    fake = FakeLockRedis()
    fake.set_error = RuntimeError('redis down secret')
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    warnings = []
    monkeypatch.setattr(main.logger, 'warning',
                        lambda message, *args, **kwargs: warnings.append(
                            message % args if args else str(message)))
    uid = 'redis-recover'
    reg = UserRegistration(user_id=uid, repo_url='https://github.com/example/redis',
                           repo_token='secret')
    main.user_registrations[uid] = reg
    info = RepositoryInfo(user_id=uid, repo_url=reg.repo_url,
                          local_path='C:/redis', current_branch='main')
    github.prepare_checkout = AsyncMock(return_value=info)
    assert await main._initial_checkout_attach(reg) is None
    await _wait_until(lambda: uid in main._checkout_attachment_tasks)
    await asyncio.sleep(0.04)
    assert github.prepare_checkout.await_count == 0
    assert uid not in main._checkout_attach_failures
    fake.set_error = None
    await _wait_until(lambda: main.user_repos.get(uid) is info, timeout=5)
    assert github.prepare_checkout.await_count == 1
    assert uid not in main._checkout_attach_failures
    assert warnings and all('secret' not in warning for warning in warnings)
    await _wait_until(lambda: uid not in main._checkout_attachment_tasks)
    main.user_registrations.pop(uid, None)
    main.user_repos.pop(uid, None)


@pytest.mark.asyncio
async def test_checkout_attach_coalesces_replacement_and_retries_bounded(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    monkeypatch.setattr(main.config, 'workers', 1)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_WAIT_SECONDS', 0.05)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_POLL_SECONDS', 0.005)
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_DEFER_SECONDS', 0.005)
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_RETRY_DELAYS', (0.01, 0.01, 0.01))
    uid = 'coalesce-u'
    reg1 = UserRegistration(user_id=uid, repo_url='https://github.com/example/one',
                            repo_token='secret1')
    reg2 = reg1.model_copy(update={'repo_url': 'https://github.com/example/two',
                                   'repo_token': 'secret2'})
    info1 = RepositoryInfo(user_id=uid, repo_url=reg1.repo_url,
                           local_path='C:/one', current_branch='main')
    info2 = RepositoryInfo(user_id=uid, repo_url=reg2.repo_url,
                           local_path='C:/two', current_branch='main')
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def prepare(registration):
        calls.append(registration)
        if registration is reg1:
            entered.set()
            await release.wait()
            return info1
        return info2

    github.prepare_checkout = AsyncMock(side_effect=prepare)
    main.user_registrations[uid] = reg1
    main._schedule_checkout_attach(reg1)
    await asyncio.wait_for(entered.wait(), timeout=5)
    main.user_registrations[uid] = reg2
    main._schedule_checkout_attach(reg2)
    release.set()
    await _wait_until(lambda: main.user_repos.get(uid) is info2, timeout=5)
    assert calls == [reg1, reg2]
    await _wait_until(lambda: uid not in main._checkout_attachment_tasks)

    # Bounded real failures: helper counts once, scheduler retries max attempts,
    # and manual sync resets the exhausted state.
    fail_uid = 'bounded-fail'
    fail_reg = UserRegistration(user_id=fail_uid,
                                repo_url='https://github.com/example/fail',
                                repo_token='secret')
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        github.prepare_checkout.reset_mock()
        main.user_registrations[fail_uid] = fail_reg
        github.prepare_checkout = AsyncMock(return_value=None)
        outcome = await main._try_attach_registered_checkout(fail_reg)
        assert outcome.status == 'failed'
        assert main._checkout_attach_failures[fail_uid]['attempts'] == 1
        main._schedule_checkout_attach(fail_reg)
        await _wait_until(
            lambda: main._checkout_attach_failures.get(fail_uid, {}).get('attempts', 0) >= 3,
            timeout=5)
        calls_after_exhaustion = github.prepare_checkout.await_count
        await asyncio.sleep(0.08)
        assert github.prepare_checkout.await_count == calls_after_exhaustion
        assert main._checkout_attach_failures[fail_uid]['attempts'] == 3
        main._schedule_checkout_attach(fail_reg)
        await asyncio.sleep(0.05)
        assert github.prepare_checkout.await_count == calls_after_exhaustion
        github.prepare_checkout = AsyncMock(return_value=info2)
        response = await http.post(f'/api/v1/repo/{fail_uid}/sync')
        assert response.status_code == 200 and response.json()['status'] == 'queued'
        await _wait_until(lambda: main.user_repos.get(fail_uid) is info2 and
                          fail_uid not in main._checkout_attach_failures, timeout=5)
    for key_uid in (uid, fail_uid):
        main.user_registrations.pop(key_uid, None)
        main.user_repos.pop(key_uid, None)
        main._checkout_attach_failures.pop(key_uid, None)


@pytest.mark.asyncio
async def test_manual_sync_deferred_attach_retries_independent_of_workers(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main.config, 'workers', 1)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_WAIT_SECONDS', 0.03)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_POLL_SECONDS', 0.01)
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_DEFER_SECONDS', 0.01)
    fake = FakeLockRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    uid = 'sync-defer'
    reg = UserRegistration(user_id=uid, repo_url='https://github.com/example/sync',
                           repo_token='secret')
    info = RepositoryInfo(user_id=uid, repo_url=reg.repo_url,
                          local_path='C:/sync', current_branch='main')
    github.prepare_checkout = AsyncMock(return_value=info)
    key = f'{main.CHECKOUT_LOCK_PREFIX}{uid}'
    fake.locks[key] = 'other'
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        github.prepare_checkout.reset_mock()
        main.user_registrations[uid] = reg
        response = await http.post(f'/api/v1/repo/{uid}/sync')
        assert response.status_code == 200 and response.json()['status'] == 'queued'
        store = main.get_job_store()
        jobs = [j for j in store.list_jobs(kind=main.CHECKOUT_ATTACH_JOB_KIND)
                if j.scope_key == uid]
        assert len(jobs) == 1
        assert jobs[0].status == 'pending' and jobs[0].attempts == 0
        assert jobs[0].payload.get('reason') == 'sync'
        assert jobs[0].payload.get('broadcast') is False
        assert uid not in main._checkout_attachment_tasks
        assert github.prepare_checkout.await_count == 0
        assert uid not in main._checkout_attach_failures
        fake.locks.pop(key, None)
        await _wait_until(lambda: main.user_repos.get(uid) is info, timeout=5)
        await _wait_until(
            lambda: store.get(jobs[0].job_id).status == 'succeeded', timeout=5)
        assert github.prepare_checkout.await_count == 1
        assert uid not in main._checkout_attach_failures
    main.user_registrations.pop(uid, None)
    main.user_repos.pop(uid, None)


@pytest.mark.asyncio
async def test_pull_helper_busy_review_fallback_and_publication_not_blocked(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main.config, 'workers', 1)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_WAIT_SECONDS', 0.03)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_POLL_SECONDS', 0.01)
    fake = FakeLockRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    uid = 'pull-u'
    reg = UserRegistration(user_id=uid, repo_url='https://github.com/example/pull',
                           repo_token='secret-token')
    info = RepositoryInfo(user_id=uid, repo_url=reg.repo_url,
                          local_path='C:/pull', current_branch='main')
    main.user_registrations[uid] = reg
    main.user_repos[uid] = info
    github.pull_repository = AsyncMock(return_value=True)
    key = f'{main.CHECKOUT_LOCK_PREFIX}{uid}'
    fake.locks[key] = 'other'
    assert await main._pull_registered_checkout(reg) is False
    assert github.pull_repository.await_count == 0
    # Review while pull is busy still proceeds with the existing checkout.
    analyzer = Mock()
    analyzer.review_pull_request = AsyncMock(return_value='review-result')
    monkeypatch.setattr(main, 'get_ai_analyzer', lambda: analyzer)
    review = await main._review_changes(reg, {'diff': 'x'}, SimpleNamespace(),
                                        'main', 'feature')
    assert review == 'review-result'
    assert github.pull_repository.await_count == 0
    analyzer.review_pull_request.assert_awaited_once()
    fake.locks.pop(key, None)
    assert await main._pull_registered_checkout(reg) is True
    github.pull_repository.assert_awaited_once_with(uid, token='secret-token')

    # Publication is deliberately not serialized by checkout maintenance lock.
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        monkeypatch.setattr(main, '_active_redis', lambda: None)
        pub_uid = 'pub-bypass'
        reg_pub = dict(REG, user_id=pub_uid,
                       repo_url='https://github.com/example/pub-bypass')
        github.prepare_checkout = AsyncMock(return_value=RepositoryInfo(
            user_id=pub_uid, repo_url=reg_pub['repo_url'],
            local_path=str(tmp_path), current_branch='main'))
        assert (await http.post('/api/v1/register', json=reg_pub)).is_success
        from database.report_store import save_html_report
        registration = main.user_registrations[pub_uid]
        report_id = save_html_report(
            tmp_path / 'pub.html', 'review', user_id=pub_uid, proposals_count=1,
            publication_target=main._publication_target(registration),
            proposals_json=json.dumps([dict(
                target_file='processor.py', original_code='return items[index]',
                suggested_code='return None')]))
        github.publish_fixes = AsyncMock(return_value='abc123')
        held, release = asyncio.Event(), asyncio.Event()

        async def hold_checkout():
            async with main._checkout_lock(pub_uid) as acquired:
                assert acquired is True
                held.set()
                await release.wait()

        holder = asyncio.create_task(hold_checkout())
        await asyncio.wait_for(held.wait(), timeout=5)
        response = await http.post(f'/api/v1/fix/apply/{pub_uid}',
                                   json=dict(report_id=report_id,
                                             branch_name='review/bypass'))
        assert response.status_code == 200 and response.json()['status'] == 'queued'
        store = main.get_job_store()
        await _wait_until(lambda: any(
            job.subject_id == report_id and job.status == 'succeeded'
            for job in store.list_jobs(kind=main.PUBLISH_JOB_KIND)), timeout=5)
        assert main.get_report_store().get(report_id).fix_status == 'pushed'
        release.set()
        await asyncio.wait_for(holder, timeout=5)
    main.user_registrations.pop(uid, None)
    main.user_repos.pop(uid, None)


@pytest.mark.asyncio
async def test_local_delete_cancels_pending_checkout_attach(offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    uid = 'delete-pending'
    reg = UserRegistration(user_id=uid, repo_url='https://github.com/example/delete-pending',
                           repo_token='secret')
    info = RepositoryInfo(user_id=uid, repo_url=reg.repo_url,
                          local_path='C:/delete-pending', current_branch='main')
    calls = []

    async def prepare(registration):
        calls.append(registration.user_id)
        return info

    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        github.prepare_checkout = AsyncMock(side_effect=prepare)
        assert main.get_token_store().create_registration(
            uid, repo_url=reg.repo_url, repo_token=reg.repo_token,
            base_branch=reg.base_branch, owner='alice',
            created_at=reg.created_at.isoformat()) is True
        main.user_registrations[uid] = reg
        main._registration_owners[uid] = 'alice'
        main._record_checkout_failure(uid, reg)
        main._schedule_checkout_attach(reg)
        await _wait_until(lambda: uid in main._checkout_attachment_tasks)
        task = main._checkout_attachment_tasks[uid]
        await asyncio.sleep(0.01)
        assert not task.done()
        response = await http.delete(f'/api/v1/user/{uid}')
        assert response.status_code == 200
        await asyncio.sleep(0.02)
        assert task.cancelled()
        assert uid not in main._checkout_attach_requests
        assert uid not in main._checkout_attachment_tasks
        assert uid not in main._checkout_attach_failures
        assert uid not in main.user_registrations and uid not in main.user_repos
        assert uid not in calls and github.prepare_checkout.await_count == 0


@pytest.mark.asyncio
async def test_initial_checkout_attach_forwards_local_locks_to_retry_scheduler(
        offline_server, monkeypatch):
    import main
    main, github, _ = offline_server
    uid = 'forward-locks'
    reg = UserRegistration(user_id=uid, repo_url='https://github.com/example/forward',
                           repo_token='secret')
    main.user_registrations[uid] = reg
    locks = {}
    captured = []
    monkeypatch.setattr(main, '_try_attach_registered_checkout',
                        AsyncMock(return_value=main._CheckoutAttachOutcome('deferred')))
    monkeypatch.setattr(main, '_schedule_checkout_attach',
                        lambda registration, **kwargs: captured.append((registration, kwargs)))
    assert await main._initial_checkout_attach(reg, local_locks=locks) is None
    assert captured == [(reg, {'local_locks': locks})]
    main.user_registrations.pop(uid, None)


def test_registration_state_lock_resets_for_new_event_loop(offline_server, monkeypatch):
    import main
    main, _, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)

    def contended_cycle():
        async def cycle():
            async with main.app.router.lifespan_context(main.app):
                lock = main._registration_lock()

                async def holder():
                    async with lock:
                        await asyncio.sleep(0.01)

                task = asyncio.create_task(holder())
                await asyncio.sleep(0.001)
                async with lock:
                    pass
                await task
                return lock
        return asyncio.run(cycle())

    first = contended_cycle()
    assert main._registration_state_lock is None
    second = contended_cycle()
    assert main._registration_state_lock is None
    assert first is not second
