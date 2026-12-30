"""H10 production service-token provisioning, WebSocket auth and client tests."""

import asyncio
import hashlib
import logging
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from auth import (
    AuthManager, SERVICE_TOKEN_PREFIX, ServiceToken, _service_token_hash,
    new_service_token, valid_service_token_format,
)
from utils.models import UserRegistration


VIEWER_PASSWORD = 'Viewer pass 123!'


def _production(offline_server, monkeypatch):
    main, _, _ = offline_server
    monkeypatch.setattr(main, 'PROFILE', 'production')
    monkeypatch.setattr(main, 'COOKIE_SECURE', True)
    monkeypatch.setattr(main, '_load_registrations', lambda: None)
    return main


def _add_registration(main, uid, owner=''):
    reg = UserRegistration(
        user_id=uid,
        repo_url='https://github.com/example/repo',
        base_branch='main',
        repo_token='repo-token-hidden',
        access_token='access-token-hidden',
        email='h10-reg@example.invalid',
        notification_email='h10-notify@example.invalid',
        created_at='2026-01-01T10:00:00+00:00',
    )
    main.user_registrations[uid] = reg
    main._registration_owners[uid] = owner
    return reg


def _cleanup_registration(main, uid, *, store=False):
    main.user_registrations.pop(uid, None)
    main._registration_owners.pop(uid, None)
    main.user_repos.pop(uid, None)
    main.manager.log_buffers.pop(uid, None)
    main.manager._has_errors.pop(uid, None)
    main.manager.websockets.pop(uid, None)
    main.manager.active_connections.pop(uid, None)
    for metadata in (main.manager.service_tokens,
                     main.manager.service_users,
                     main.manager.service_ids,
                     main.manager.service_kinds):
        for ws in list(metadata):
            if metadata[ws] == uid or (
                    metadata is main.manager.service_ids and metadata[ws] == uid):
                metadata.pop(ws, None)
    if store:
        try:
            main.get_token_store().delete_registration(uid)
        except Exception:
            pass


def _make_user(main, username, role='viewer', password=VIEWER_PASSWORD):
    try:
        main._auth.create_user(username, password, role=role)
    except Exception:
        pass
    user = main._auth.get_user_by_username(username)
    assert user is not None
    return user


def _session(main, username, role='viewer'):
    user = _make_user(main, username, role=role)
    token = main._auth.create_session(user)
    return user, token


def _hash(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _login_prod(client, username='admin', password='admin'):
    page = client.get('/login')
    assert page.status_code == 200
    csrf = client.cookies.get('csrf_token')
    assert csrf
    response = client.post('/login', data={
        'username': username, 'password': password, 'csrf_token': csrf,
    }, follow_redirects=False)
    assert response.status_code == 302, response.text
    token = client.cookies.get('session_token')
    assert token
    return csrf, token


def _ws_rejected(client, uid, headers=None, query=''):
    with pytest.raises(Exception):
        with client.websocket_connect(
                f'/ws/logs/{uid}{query}', headers=headers or {}) as ws:
            ws.receive_json()


class FakeHeaders:
    def __init__(self, raw=None, mapping=None):
        self._raw = list(raw or [])
        self._mapping = dict(mapping or {})

    def getlist(self, key):
        wanted = key.lower().encode('latin-1')
        return [value.decode('latin-1') for name, value in self._raw
                if name.lower() == wanted]

    def get(self, key, default=None):
        wanted = key.lower()
        for name, value in self._raw:
            if name.decode('latin-1').lower() == wanted:
                return value.decode('latin-1')
        for name, value in self._mapping.items():
            if name.lower() == wanted:
                return value
        return default


class FakeSocket:
    def __init__(self, *, headers=None, cookies=None, on_accept=None):
        self.headers = headers or FakeHeaders()
        self.cookies = dict(cookies or {})
        self.accepted = False
        self.closed = []
        self.on_accept = on_accept

    async def accept(self):
        self.accepted = True
        if self.on_accept is not None:
            self.on_accept()

    async def close(self, code=1000):
        self.closed.append(code)

    async def receive(self):
        return {'type': 'websocket.disconnect'}


def test_sqlite_service_token_store_schema_lifecycle_and_rollback(tmp_path):
    manager = AuthManager(db_path=tmp_path / 'auth.db', profile='trusted-local')
    admin = manager.get_user_by_username('admin')
    assert admin is not None
    raw, old = manager.rotate_service_token('svc-store', 'admin')
    assert old == []
    assert raw.startswith(SERVICE_TOKEN_PREFIX)
    assert valid_service_token_format(raw)
    assert not valid_service_token_format('acs_ bad')
    assert not valid_service_token_format('acs_' + 'x' * 200)
    assert manager.verify_service_token(raw) == ServiceToken(
        service_id='svc-store', username='admin',
        token_hash=_hash(raw), created_at=manager.verify_service_token(raw).created_at,
    )
    db = sqlite3.connect(tmp_path / 'auth.db')
    try:
        rows = db.execute('SELECT token_hash, service_id, username, created_at '
                          'FROM service_tokens').fetchall()
        assert len(rows) == 1 and rows[0][0] == _hash(raw)
        assert raw not in str(rows)
        assert db.execute("SELECT name FROM sqlite_master WHERE type='index' "
                          "AND name='idx_service_tokens_username'").fetchone()
    finally:
        db.close()
    assert raw.encode() not in (tmp_path / 'auth.db').read_bytes()

    raw2, old2 = manager.rotate_service_token('svc-store', 'admin')
    assert old2 == [_hash(raw)]
    assert manager.verify_service_token(raw) is None
    assert manager.verify_service_token(raw2).service_id == 'svc-store'
    assert manager.revoked_service_token_hashes('admin') == [_hash(raw2)]
    assert manager.revoked_service_token_hashes('') == []
    assert manager.revoke_service_token('svc-store') == [_hash(raw2)]
    assert manager.revoke_service_token('svc-store') == []
    assert manager.verify_service_token(raw2) is None

    # Insert failure rolls back the preceding delete, preserving old token.
    raw3, _ = manager.rotate_service_token('svc-rollback', 'admin')
    conn = sqlite3.connect(tmp_path / 'auth.db')
    try:
        conn.execute("CREATE TRIGGER fail_insert BEFORE INSERT ON service_tokens "
                     "BEGIN SELECT RAISE(ABORT, 'fail'); END")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(Exception):
        manager.rotate_service_token('svc-rollback', 'admin')
    assert manager.verify_service_token(raw3).service_id == 'svc-rollback'
    conn = sqlite3.connect(tmp_path / 'auth.db')
    try:
        conn.execute('DROP TRIGGER fail_insert')
        conn.commit()
    finally:
        conn.close()

    # Disabled/missing account rejects tokens.
    viewer = manager.create_user('h10-store-viewer', VIEWER_PASSWORD, role='viewer')
    disabled_raw, _ = manager.rotate_service_token('svc-viewer', 'h10-store-viewer')
    assert manager.verify_service_token(disabled_raw).username == 'h10-store-viewer'
    conn = sqlite3.connect(tmp_path / 'auth.db')
    try:
        conn.execute('UPDATE users SET disabled = 1 WHERE username = ?',
                     ('h10-store-viewer',))
        conn.commit()
    finally:
        conn.close()
    assert manager.verify_service_token(disabled_raw) is None
    conn = sqlite3.connect(tmp_path / 'auth.db')
    try:
        conn.execute('UPDATE users SET disabled = 0 WHERE username = ?',
                     ('h10-store-viewer',))
        conn.commit()
    finally:
        conn.close()
    missing_raw, _ = manager.rotate_service_token('svc-ghost', 'ghost-user')
    assert manager.verify_service_token(missing_raw) is None
    long_raw, _ = manager.rotate_service_token('svc-long', 'u' * 100)
    assert manager.revoke_service_token('svc-long') == [_hash(long_raw)]

    # Atomic user deletion returns both session and service-token hashes.
    viewer_row = manager.get_user_by_username('h10-store-viewer')
    session_token = manager.create_session(viewer_row)
    deleted, session_hashes, service_hashes = (
        manager.delete_user_with_revoked_hashes(viewer_row.id))
    assert deleted is True
    assert session_hashes == [_hash(session_token)]
    assert service_hashes == [_hash(disabled_raw)]
    assert manager.verify_service_token(disabled_raw) is None
    assert manager.get_session(session_token) is None

    # Delete failure rolls back user, sessions and tokens together.
    manager.create_user('h10-delete-victim', VIEWER_PASSWORD, role='viewer')
    victim = manager.get_user_by_username('h10-delete-victim')
    victim_session = manager.create_session(victim)
    victim_raw, _ = manager.rotate_service_token('svc-victim', 'h10-delete-victim')
    conn = sqlite3.connect(tmp_path / 'auth.db')
    try:
        conn.execute("CREATE TRIGGER fail_delete BEFORE DELETE ON users "
                     "BEGIN SELECT RAISE(ABORT, 'fail'); END")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(Exception):
        manager.delete_user_with_revoked_hashes(victim.id)
    assert manager.get_session(victim_session) is not None
    assert manager.verify_service_token(victim_raw) is not None
    conn = sqlite3.connect(tmp_path / 'auth.db')
    try:
        conn.execute('DROP TRIGGER fail_delete')
        conn.commit()
    finally:
        conn.close()
    deleted, session_hashes, service_hashes = (
        manager.delete_user_with_revoked_hashes(victim.id))
    assert deleted and _hash(victim_session) in session_hashes
    assert _hash(victim_raw) in service_hashes
    assert manager.delete_user(999999) is False


def test_sqlite_concurrent_rotate_revoke_and_delete(tmp_path):
    manager = AuthManager(db_path=tmp_path / 'auth.db', profile='trusted-local')
    manager.create_user('h10-race', VIEWER_PASSWORD, role='viewer')
    initial, _ = manager.rotate_service_token('svc-race', 'h10-race')
    barrier = threading.Barrier(2)
    results = {}

    def rotate_runner():
        barrier.wait()
        results['rotate'] = manager.rotate_service_token('svc-race', 'h10-race')

    def revoke_runner():
        barrier.wait()
        results['revoke'] = manager.revoke_service_token('svc-race')

    t1 = threading.Thread(target=rotate_runner)
    t2 = threading.Thread(target=revoke_runner)
    t1.start(); t2.start(); t1.join(); t2.join()
    raw_rot, old_rot = results['rotate']
    revoked = results['revoke']
    assert _hash(initial) in old_rot + revoked
    if manager.verify_service_token(raw_rot) is not None:
        assert _hash(raw_rot) not in revoked
    else:
        assert _hash(raw_rot) in revoked

    # Concurrent rotations: every replaced hash is returned and one final token wins.
    token0, _ = manager.rotate_service_token('svc-race2', 'h10-race')
    barrier2 = threading.Barrier(2)
    outs = [None, None]

    def rotate_two(index):
        barrier2.wait()
        outs[index] = manager.rotate_service_token('svc-race2', 'h10-race')

    threads = [threading.Thread(target=rotate_two, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    first_raw, first_old = outs[0]
    second_raw, second_old = outs[1]
    active = [raw for raw in (first_raw, second_raw)
              if manager.verify_service_token(raw) is not None]
    assert len(active) == 1
    inactive_raw = next(raw for raw in (first_raw, second_raw) if raw != active[0])
    assert set(first_old + second_old) == {_hash(token0), _hash(inactive_raw)}

    # User delete vs rotate returns actual hashes; deleted user's token never verifies.
    victim = manager.get_user_by_username('h10-race')
    user_token, _ = manager.rotate_service_token('svc-race3', 'h10-race')
    barrier3 = threading.Barrier(2)
    race = {}

    def rotate_three():
        barrier3.wait()
        race['rotate'] = manager.rotate_service_token('svc-race3', 'h10-race')

    def delete_three():
        barrier3.wait()
        race['delete'] = manager.delete_user_with_revoked_hashes(victim.id)

    t3 = threading.Thread(target=rotate_three)
    t4 = threading.Thread(target=delete_three)
    t3.start(); t4.start(); t3.join(); t4.join()
    rotated_raw, rotated_old = race['rotate']
    deleted, session_hashes, service_hashes = race['delete']
    assert deleted is True
    assert _hash(user_token) in rotated_old + service_hashes
    assert manager.verify_service_token(rotated_raw) is None


@pytest.mark.asyncio
async def test_production_provisioning_http_and_ws_accept(offline_server, monkeypatch):
    import main
    main = _production(offline_server, monkeypatch)
    uid = 'h10-prod-svc'
    reg = _add_registration(main, uid, owner='admin')
    main._save_registration(reg, owner='admin')
    events = []
    monkeypatch.setattr(main.manager, '_publish', lambda kind, payload: events.append((kind, payload)))
    broadcast = AsyncMock()
    monkeypatch.setattr(main.manager, 'broadcast_dashboard', broadcast)
    try:
        clean_client = TestClient(main.app, base_url='https://testserver')
        clean_client.get('/login')
        clean_csrf = clean_client.cookies.get('csrf_token')
        unauth = clean_client.post(f'/api/v1/repo/{uid}/service-token', headers={
            'X-CSRF-Token': clean_csrf})
        assert unauth.status_code == 401
        with TestClient(main.app, base_url='https://testserver') as client:
            csrf, admin_token = _login_prod(client)
            headers = {'X-CSRF-Token': csrf, 'Origin': 'https://testserver'}
            missing_csrf = client.post(
                f'/api/v1/repo/{uid}/service-token', headers={'Origin': 'https://testserver'})
            assert missing_csrf.status_code == 403
            assert 'CSRF' in missing_csrf.json()['detail']
            resp = client.post(f'/api/v1/repo/{uid}/service-token', headers=headers)
            assert resp.status_code == 200, resp.text
            assert resp.headers.get('cache-control') == 'no-store'
            data = resp.json()
            token = data['token']
            assert data['service_id'] == uid and data['binding_account'] == 'admin'
            assert token.startswith(SERVICE_TOKEN_PREFIX)
            assert main._auth.verify_service_token(token).username == 'admin'
            assert _hash(token) in main._auth.revoked_service_token_hashes('admin')
            while True:
                if not events:
                    break
                kind, payload = events.pop(0)
                assert token not in str(payload)

            # Viewer is denied admin-only provisioning.
            viewer = _make_user(main, 'h10-prod-viewer')
            viewer_token = main._auth.create_session(viewer)
            viewer_client = TestClient(main.app, base_url='https://testserver')
            vcsrf, _ = _login_prod(viewer_client, 'h10-prod-viewer', VIEWER_PASSWORD)
            denied = viewer_client.post(
                f'/api/v1/repo/{uid}/service-token',
                headers={'X-CSRF-Token': vcsrf, 'Origin': 'https://testserver'})
            assert denied.status_code == 403
            main._auth.delete_session(viewer_token)

            assert client.post('/api/v1/repo/missing-service/service-token',
                               headers=headers).status_code == 404
            assert client.post('/api/v1/repo/' + 'a' * 130 + '/service-token',
                               headers=headers).status_code == 404

            # Service token authenticates log WS without a cookie/session.
            ws_headers = {'Authorization': f'Bearer {token}'}
            with client.websocket_connect(f'/ws/logs/{uid}', headers=ws_headers) as ws:
                socket = main.manager.websockets[uid]
                assert main.manager.service_kinds[socket] == 'service_token'
                assert main.manager.service_users[socket] == 'admin'
                assert main.manager.service_ids[socket] == uid
                assert main.manager.service_tokens[socket] == _hash(token)
                resp2 = client.post(f'/api/v1/repo/{uid}/service-token', headers=headers)
                assert resp2.status_code == 200
                token2 = resp2.json()['token']
                assert token2 != token
                assert main._auth.verify_service_token(token) is None
                assert main._auth.verify_service_token(token2).service_id == uid
            # Service token is not accepted on dashboard or HTTP APIs.
            assert clean_client.get('/api/v1/connections',
                                    headers={'Authorization': f'Bearer {token2}'}).status_code == 401
            with pytest.raises(Exception):
                with clean_client.websocket_connect(
                        '/ws/dashboard',
                        headers={'Authorization': f'Bearer {token2}'}) as ws:
                    ws.receive_json()
            with pytest.raises(Exception):
                with clean_client.websocket_connect(
                        '/ws/dashboard',
                        headers={'Cookie': f'session_token={token2}'}) as ws:
                    ws.receive_json()
            assert any(kind == 'close_dashboard_tokens'
                       and _hash(token) in payload.get('token_hashes', [])
                       and token not in str(payload) and token2 not in str(payload)
                       for kind, payload in events)
            assert main.manager.service_kinds == {} or uid not in main.manager.websockets

            # Revocation endpoint is idempotent and closes by hash.
            revoke = client.delete(f'/api/v1/repo/{uid}/service-token', headers=headers)
            assert revoke.status_code == 200 and revoke.json()['revoked'] is True
            assert main._auth.verify_service_token(token2) is None
            revoke2 = client.delete(f'/api/v1/repo/{uid}/service-token', headers=headers)
            assert revoke2.status_code == 200 and revoke2.json()['revoked'] is False
            assert any(_hash(token2) in payload.get('token_hashes', [])
                       for kind, payload in events if kind == 'close_dashboard_tokens')
            main._auth.delete_session(admin_token)
    finally:
        _cleanup_registration(main, uid, store=True)
        main._auth.revoke_service_token(uid)


@pytest.mark.asyncio
async def test_service_token_ws_rejections_revalidation_and_metadata(offline_server, monkeypatch):
    import main
    main = _production(offline_server, monkeypatch)
    token = 'acs_' + 'a' * 43
    uid = 'h10-ws-svc'
    other = 'h10-ws-other'
    invisible_uid = 'h10-ws-invisible'
    _add_registration(main, uid, owner='admin')
    _add_registration(main, other, owner='admin')
    _add_registration(main, invisible_uid, owner='admin')
    admin = main._auth.get_user_by_username('admin')
    admin_token = main._auth.create_session(admin)
    viewer = _make_user(main, 'h10-ws-viewer')
    viewer_token = main._auth.create_session(viewer)
    bad_user = _make_user(main, 'h10-ws-disabled')
    bad_user_token = main._auth.create_session(bad_user)
    conn = main._auth._conn()
    try:
        conn.execute('UPDATE users SET disabled = 1 WHERE username = ?',
                     (bad_user.username,))
        conn.commit()
    finally:
        conn.close()
    issued, _ = main._auth.rotate_service_token(uid, 'admin')
    issued_other, _ = main._auth.rotate_service_token(other, 'admin')
    invisible, _ = main._auth.rotate_service_token(invisible_uid, 'h10-ws-viewer')
    try:
        cases = [
            (uid, FakeHeaders(raw=[(b'authorization', b'Bearer acs_')]),
             {}, False),
            (uid, FakeHeaders(raw=[(b'authorization', f'Bearer acs_{"z" * 200}'.encode())]),
             {'session_token': admin_token}, False),
            (invisible_uid, FakeHeaders(raw=[(b'authorization', f'Bearer {invisible}'.encode())]),
             {}, False),
            (uid, FakeHeaders(raw=[(b'authorization', f'Bearer {issued_other}'.encode())]),
             {}, False),
            (uid, FakeHeaders(), {'session_token': issued}, False),
        ]
        for target, headers, cookies, accepted in cases:
            fake = FakeSocket(headers=headers, cookies=cookies)
            await main.websocket_logs(fake, target)
            assert fake.accepted is False
            assert fake.closed == [1008]
            assert target not in main.manager.websockets
            assert target not in main.manager.service_ids.values()

        # Valid service token accepted; Origin absent and same-host both accepted.
        for origin in (None, 'https://testserver'):
            raw = []
            if origin:
                raw += [(b'host', b'testserver'), (b'origin', origin.encode())]
            raw += [(b'authorization', f'Bearer {issued}'.encode())]
            fake = FakeSocket(headers=FakeHeaders(raw=raw))
            await main.websocket_logs(fake, uid)
            assert fake.accepted is True
            assert fake.closed == []
            assert main.manager.service_kinds == {}
            main.manager.disconnect(uid, fake)

        # Wrong Origin rejected pre-accept.
        fake = FakeSocket(headers=FakeHeaders(raw=[
            (b'host', b'testserver'), (b'origin', b'https://evil.example'),
            (b'authorization', f'Bearer {issued}'.encode())]))
        await main.websocket_logs(fake, uid)
        assert fake.accepted is False and fake.closed == [1008]

        # Post-accept token revocation / disable / registration loss.
        def revoke_token():
            main._auth.revoke_service_token(uid)

        fake = FakeSocket(headers=FakeHeaders(raw=[
            (b'authorization', f'Bearer {issued}'.encode())]), on_accept=revoke_token)
        await main.websocket_logs(fake, uid)
        assert fake.accepted is True and fake.closed == [1008]
        assert uid not in main.manager.websockets

        issued2, _ = main._auth.rotate_service_token(uid, 'admin')

        def disable_account():
            conn2 = main._auth._conn()
            try:
                conn2.execute('UPDATE users SET disabled = 1 WHERE username = ?',
                              ('admin',))
                conn2.commit()
            finally:
                conn2.close()

        fake = FakeSocket(headers=FakeHeaders(raw=[
            (b'authorization', f'Bearer {issued2}'.encode())]), on_accept=disable_account)
        await main.websocket_logs(fake, uid)
        assert fake.accepted is True and fake.closed == [1008]
        conn2 = main._auth._conn()
        try:
            conn2.execute('UPDATE users SET disabled = 0 WHERE username = ?',
                          ('admin',))
            conn2.commit()
        finally:
            conn2.close()
        issued3, _ = main._auth.rotate_service_token(uid, 'admin')

        def drop_registration():
            _cleanup_registration(main, uid)

        fake = FakeSocket(headers=FakeHeaders(raw=[
            (b'authorization', f'Bearer {issued3}'.encode())]), on_accept=drop_registration)
        await main.websocket_logs(fake, uid)
        assert fake.accepted is True and fake.closed == [1008]
        assert uid not in main.manager.websockets
        # Re-add registration for cleanup symmetry.
        _add_registration(main, uid, owner='admin')
    finally:
        for service in (uid, other, invisible_uid):
            _cleanup_registration(main, service)
        main._auth.revoke_service_token(uid)
        main._auth.revoke_service_token(other)
        main._auth.revoke_service_token(invisible_uid)
        for tok in (admin_token, viewer_token, bad_user_token):
            main._auth.delete_session(tok)


@pytest.mark.asyncio
async def test_service_token_socket_kind_revocation_logout_and_deletion(offline_server, monkeypatch):
    import main
    main = _production(offline_server, monkeypatch)
    uid = 'h10-kind-svc'
    _add_registration(main, uid, owner='admin')
    raw, _ = main._auth.rotate_service_token(uid, 'admin')
    events = []
    monkeypatch.setattr(main.manager, '_publish', lambda kind, payload: events.append((kind, payload)))
    token_socket = FakeSocket()
    session_socket = FakeSocket()
    main.manager.register_connection(token_socket, uid, username='admin',
                                     token=raw, auth_kind='service_token')
    main.manager.register_connection(session_socket, 'h10-session-svc', username='admin',
                                     token='session-token', auth_kind='session')
    main.manager.add_log(uid, main.LogEntry(level='INFO', user_id=uid, message='keep'))
    logs_before = list(main.manager.log_buffers[uid])
    await main.manager.close_service_for('admin')
    assert session_socket.closed == [1008]
    assert token_socket.closed == []
    assert main.manager.websockets.get(uid) is token_socket
    await main.manager.close_service_for_token_hashes({_hash(raw)})
    assert token_socket.closed == [1008]
    assert uid not in main.manager.websockets
    assert main.manager.log_buffers[uid] == logs_before
    assert not any(kind == 'disconnection' for kind, _ in events)

    # Ad-hoc remote close event hashes close both classes and preserve buffers.
    raw2, _ = main._auth.rotate_service_token(uid, 'admin')
    remote_socket = FakeSocket()
    main.manager.register_connection(remote_socket, uid, username='admin',
                                     token=raw2, auth_kind='service_token')
    await main._apply_remote_event('close_dashboard_tokens',
                                   {'token_hashes': [_hash(raw2)]})
    assert remote_socket.closed == [1008] and uid not in main.manager.websockets
    assert main.manager.log_buffers[uid] == logs_before
    _cleanup_registration(main, uid)
    main._auth.revoke_service_token(uid)


def test_user_deletion_revokes_service_token_socket(offline_server, monkeypatch):
    import main
    main = _production(offline_server, monkeypatch)
    events = []
    monkeypatch.setattr(main.manager, '_publish',
                        lambda kind, payload: events.append((kind, payload)))
    viewer = _make_user(main, 'h10-delete-user')
    viewer_session = main._auth.create_session(viewer)
    viewer_raw, _ = main._auth.rotate_service_token(
        'h10-delete-svc', 'h10-delete-user')
    _add_registration(main, 'h10-delete-svc', owner='h10-delete-user')
    viewer_socket = FakeSocket()
    main.manager.register_connection(
        viewer_socket, 'h10-delete-svc', username='h10-delete-user',
        token=viewer_raw, auth_kind='service_token')
    try:
        with TestClient(main.app, base_url='https://testserver') as client:
            csrf, _ = _login_prod(client)
            resp = client.delete('/api/v1/users/h10-delete-user', headers={
                'X-CSRF-Token': csrf, 'Origin': 'https://testserver'})
            assert resp.status_code == 200, resp.text
        assert viewer_socket.closed == [1008]
        assert main._auth.verify_service_token(viewer_raw) is None
        assert any(kind == 'close_dashboard_tokens'
                   and _hash(viewer_raw) in payload['token_hashes']
                   and viewer_raw not in str(payload)
                   for kind, payload in events)
        assert main.manager.service_kinds == {}
    finally:
        _cleanup_registration(main, 'h10-delete-svc')
        main._auth.delete_session(viewer_session)


@pytest.mark.asyncio
async def test_registration_duplicate_and_create_race_preserve_token(offline_server, monkeypatch):
    import main
    main, _, _ = offline_server
    uid = 'h10-dup-svc'
    _cleanup_registration(main, uid, store=True)
    reg = UserRegistration(user_id=uid, repo_url='https://github.com/example/dup',
                           base_branch='main', created_at='2026-03-01T10:00:00+00:00')
    main._save_registration(reg, owner='admin')
    _add_registration(main, uid, owner='admin')
    raw, _ = main._auth.rotate_service_token(uid, 'admin')
    events = []
    monkeypatch.setattr(main.manager, '_publish', lambda kind, payload: events.append((kind, payload)))
    from httpx import ASGITransport, AsyncClient
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        before = len(events)
        duplicate = await http.post('/api/v1/register', json=reg.model_dump(mode='json'))
        assert duplicate.status_code == 409
        assert main._auth.verify_service_token(raw) is not None
        assert len(events) == before

        # Cross-worker insert race after a missing pre-check must not revoke winner tokens.
        _cleanup_registration(main, uid, store=False)
        main.get_token_store().delete_registration(uid)
        monkeypatch.setattr(main, '_create_registration', lambda reg, owner='': False)
        raced = await http.post('/api/v1/register', json=reg.model_dump(mode='json'))
        assert raced.status_code == 409
        assert main._auth.verify_service_token(raw) is not None
        assert len(events) == before
        monkeypatch.setattr(main, '_create_registration',
                            lambda reg, owner='': main.get_token_store().create_registration(
                                reg.user_id, email=reg.email, repo_url=reg.repo_url,
                                repo_token=reg.repo_token,
                                base_branch=reg.base_branch,
                                notification_email=reg.notification_email,
                                owner=owner, created_at=reg.created_at.isoformat()))
        # Re-registration success revokes the stale token before upsert event.
        _cleanup_registration(main, uid, store=False)
        created = await http.post('/api/v1/register', json=reg.model_dump(mode='json'))
        assert created.status_code == 200
        assert main._auth.verify_service_token(raw) is None
        kinds = [kind for kind, _ in events[before:]]
        assert 'close_dashboard_tokens' in kinds and kinds.index('close_dashboard_tokens') < kinds.index('registration')
    _cleanup_registration(main, uid, store=True)
    main._auth.revoke_service_token(uid)


@pytest.mark.asyncio
async def test_registration_delete_and_create_failure_paths(offline_server, monkeypatch):
    import main
    main, _, _ = offline_server
    events = []
    monkeypatch.setattr(main.manager, '_publish',
                        lambda kind, payload: events.append((kind, payload)))
    uid = 'h10-life-svc'
    reg = UserRegistration(user_id=uid, repo_url='https://github.com/example/life',
                           base_branch='main', created_at='2026-03-02T10:00:00+00:00')
    client = TestClient(main.app, base_url='http://testserver')
    store = main.get_token_store()
    original_revoke = main._auth.revoke_service_token
    original_delete = store.delete_registration
    try:
        # Create-side revocation failure compensates and returns 503.
        monkeypatch.setattr(main._auth, 'revoke_service_token',
                            lambda service_id: (_ for _ in ()).throw(RuntimeError('down')))
        created = client.post('/api/v1/register', json=reg.model_dump(mode='json'))
        assert created.status_code == 503
        assert store.get_registration(uid) is None
        assert uid not in main.user_registrations
        monkeypatch.setattr(main._auth, 'revoke_service_token', original_revoke)

        # Registration delete failure after revocation still closes/publishes hashes.
        _add_registration(main, uid, owner='admin')
        main._save_registration(reg, owner='admin')
        raw, _ = main._auth.rotate_service_token(uid, 'admin')
        socket = FakeSocket()
        main.manager.register_connection(socket, uid, username='admin',
                                         token=raw, auth_kind='service_token')
        main.manager.log_buffers[uid] = [main.LogEntry(
            level='INFO', user_id=uid, message='keep')]
        logs_before = list(main.manager.log_buffers[uid])
        monkeypatch.setattr(store, 'delete_registration',
                            lambda service_id: (_ for _ in ()).throw(OSError('disk')))
        resp = client.delete(f'/api/v1/user/{uid}')
        assert resp.status_code == 503
        assert socket.closed == [1008]
        assert main.manager.log_buffers[uid] == logs_before
        assert main._auth.verify_service_token(raw) is None
        assert any(kind == 'close_dashboard_tokens'
                   and _hash(raw) in payload['token_hashes']
                   for kind, payload in events)
        assert store.get_registration(uid) is not None

        # Failed auth revocation preserves registration and token.
        monkeypatch.setattr(store, 'delete_registration', original_delete)
        main.manager.disconnect(uid, socket)
        events.clear()
        raw2, _ = main._auth.rotate_service_token(uid, 'admin')
        monkeypatch.setattr(main._auth, 'revoke_service_token',
                            lambda service_id: (_ for _ in ()).throw(RuntimeError('down')))
        failed = client.delete(f'/api/v1/user/{uid}')
        assert failed.status_code == 503
        assert store.get_registration(uid) is not None
        assert main._auth.verify_service_token(raw2) is not None
        monkeypatch.setattr(main._auth, 'revoke_service_token', original_revoke)

        # Successful delete closes local socket 1000, clears buffers, publishes hash first.
        socket2 = FakeSocket()
        main.manager.register_connection(socket2, uid, username='admin',
                                         token=raw2, auth_kind='service_token')
        main.manager.log_buffers[uid] = [main.LogEntry(
            level='INFO', user_id=uid, message='clear')]
        events.clear()
        ok = client.delete(f'/api/v1/user/{uid}')
        assert ok.status_code == 200
        assert socket2.closed == [1000]
        assert uid not in main.manager.log_buffers
        kinds = [kind for kind, _ in events]
        assert kinds.index('close_dashboard_tokens') < kinds.index('registration')
        assert _hash(raw2) in next(payload['token_hashes'] for kind, payload in events
                                   if kind == 'close_dashboard_tokens')

        # Store-present/local-absent delete succeeds and revokes through store path.
        reg2 = UserRegistration(
            user_id=uid, repo_url='https://github.com/example/local-absent',
            base_branch='main', created_at='2026-03-03T10:00:00+00:00')
        main._save_registration(reg2, owner='admin')
        absent_raw, _ = main._auth.rotate_service_token(uid, 'admin')
        events.clear()
        absent = client.delete(f'/api/v1/user/{uid}')
        assert absent.status_code == 200
        assert main._auth.verify_service_token(absent_raw) is None
        assert store.get_registration(uid) is None
        assert any(kind == 'close_dashboard_tokens'
                   and _hash(absent_raw) in payload['token_hashes']
                   for kind, payload in events)
    finally:
        _cleanup_registration(main, uid, store=True)
        main._auth.revoke_service_token(uid)


def test_provisioning_validation_store_failures_and_local_permissiveness(
        offline_server, monkeypatch):
    import main
    main, _, _ = offline_server
    monkeypatch.setattr(main, '_load_registrations', lambda: None)
    uid = 'h10-edge-svc'
    reg = _add_registration(main, uid, owner='admin')
    main._save_registration(reg, owner='admin')
    events = []
    monkeypatch.setattr(main.manager, '_publish',
                        lambda kind, payload: events.append((kind, payload)))
    try:
        with TestClient(main.app, base_url='http://testserver') as client:
            # Missing active account -> 503.
            original_lookup = main._auth.get_user_by_username
            monkeypatch.setattr(main._auth, 'get_user_by_username', lambda name: None)
            no_account = client.post(f'/api/v1/repo/{uid}/service-token')
            assert no_account.status_code == 503
            assert no_account.json()['detail'] == 'Account unavailable'
            monkeypatch.setattr(main._auth, 'get_user_by_username',
                                lambda name: (_ for _ in ()).throw(ValueError()))
            bad_account = client.post(f'/api/v1/repo/{uid}/service-token')
            assert bad_account.status_code == 400
            monkeypatch.setattr(main._auth, 'get_user_by_username', original_lookup)

            # Invalid store args -> 400; store failure -> 503.
            original_rotate = main._auth.rotate_service_token
            monkeypatch.setattr(main._auth, 'rotate_service_token',
                                lambda service_id, username: (_ for _ in ()).throw(ValueError()))
            bad_args = client.post(f'/api/v1/repo/{uid}/service-token')
            assert bad_args.status_code == 400
            monkeypatch.setattr(main._auth, 'rotate_service_token',
                                lambda service_id, username: (_ for _ in ()).throw(RuntimeError('down')))
            store_down = client.post(f'/api/v1/repo/{uid}/service-token')
            assert store_down.status_code == 503
            monkeypatch.setattr(main._auth, 'rotate_service_token', original_rotate)

            # Post-rotation authoritative re-check missing -> 404 + compensation.
            before = set(main._auth.revoked_service_token_hashes('admin'))
            store = main.get_token_store()
            original_get = store.get_registration
            monkeypatch.setattr(store, 'get_registration', lambda service_id: None)
            missing = client.post(f'/api/v1/repo/{uid}/service-token')
            assert missing.status_code == 404
            assert set(main._auth.revoked_service_token_hashes('admin')) == before
            monkeypatch.setattr(store, 'get_registration', original_get)

            # Re-check read failure -> 503 + compensation.
            before = set(main._auth.revoked_service_token_hashes('admin'))
            monkeypatch.setattr(store, 'get_registration',
                                lambda service_id: (_ for _ in ()).throw(OSError('db')))
            read_failed = client.post(f'/api/v1/repo/{uid}/service-token')
            assert read_failed.status_code == 503
            assert set(main._auth.revoked_service_token_hashes('admin')) == before
            monkeypatch.setattr(store, 'get_registration', original_get)

            # Revocation failure on DELETE -> 503; unknown service -> 404.
            original_revoke = main._auth.revoke_service_token
            monkeypatch.setattr(main._auth, 'revoke_service_token',
                                lambda service_id: (_ for _ in ()).throw(RuntimeError('down')))
            revoke_down = client.delete(f'/api/v1/repo/{uid}/service-token')
            assert revoke_down.status_code == 503
            monkeypatch.setattr(main._auth, 'revoke_service_token',
                                lambda service_id: (_ for _ in ()).throw(ValueError()))
            revoke_invalid = client.delete(f'/api/v1/repo/{uid}/service-token')
            assert revoke_invalid.status_code == 400
            monkeypatch.setattr(main._auth, 'revoke_service_token', original_revoke)
            assert client.delete('/api/v1/repo/missing-edge/service-token').status_code == 404

            # Trusted-local still permissive and ignores bearer tokens on WS.
            ok = client.post(f'/api/v1/repo/{uid}/service-token')
            assert ok.status_code == 200
            token = ok.json()['token']
            with client.websocket_connect(f'/ws/logs/{uid}',
                                          headers={'Authorization': f'Bearer {token}'}):
                socket = main.manager.websockets[uid]
                assert socket not in main.manager.service_tokens
                assert socket not in main.manager.service_kinds
            assert _hash(token) in main._auth.revoked_service_token_hashes('admin')
        # Lifespan shutdown clears service_kinds along with other maps.
        main.manager.service_kinds[FakeSocket()] = 'service_token'
        with TestClient(main.app, base_url='http://testserver'):
            pass
        assert main.manager.service_kinds == {}
    finally:
        _cleanup_registration(main, uid, store=True)
        main._auth.revoke_service_token(uid)


def test_service_token_account_binding_order(offline_server, monkeypatch):
    import main
    main, _, _ = offline_server
    uid = 'h10-bind-svc'
    _add_registration(main, uid, owner='owner-name')
    calls = []

    def lookup(username):
        calls.append(username)
        if username == 'admin':
            return SimpleNamespace(username='admin', disabled=False)
        if username == 'owner-name':
            return SimpleNamespace(username='owner-name', disabled=False)
        return None

    monkeypatch.setattr(main._auth, 'get_user_by_username', lookup)
    try:
        # No caller -> owner when active.
        account = main._service_token_binding_account(uid, None)
        assert account.username == 'owner-name'
        assert calls == ['owner-name']
        # Present but missing caller falls back only to admin, not owner.
        calls.clear()
        account = main._service_token_binding_account(
            uid, SimpleNamespace(username='missing-caller'))
        assert account.username == 'admin'
        assert calls == ['missing-caller', 'admin']
        # Disabled caller also falls back only to admin.
        calls.clear()
        monkeypatch.setattr(main._auth, 'get_user_by_username',
                            lambda name: SimpleNamespace(username=name, disabled=True)
                            if name in ('disabled-caller', 'admin') else None)
        assert main._service_token_binding_account(
            uid, SimpleNamespace(username='disabled-caller')) is None
    finally:
        _cleanup_registration(main, uid)


@pytest.mark.asyncio
async def test_service_token_privacy_scan(offline_server, monkeypatch, caplog):
    import main
    main = _production(offline_server, monkeypatch)
    uid = 'h10-privacy-svc'
    _add_registration(main, uid, owner='admin')
    raw, _ = main._auth.rotate_service_token(uid, 'admin')
    events = []
    monkeypatch.setattr(main.manager, '_publish', lambda kind, payload: events.append((kind, payload)))
    caplog.set_level(logging.DEBUG)
    fake = FakeSocket(headers=FakeHeaders(raw=[
        (b'authorization', f'Bearer {raw}'.encode())]))
    await main.websocket_logs(fake, uid)
    assert fake.accepted is True
    # malformed token markers must not appear in logs or events
    bad = 'acs_' + 'secret-marker'
    bad_fake = FakeSocket(headers=FakeHeaders(raw=[
        (b'authorization', f'Bearer {bad}'.encode())]))
    await main.websocket_logs(bad_fake, uid)
    main.manager.disconnect(uid, fake)
    await main.manager.close_service_for_token_hashes({_hash(raw)})
    serialized = repr(events) + caplog.text + repr(main.manager.service_tokens) + repr(main.manager.service_users)
    assert raw not in serialized and bad not in serialized
    _cleanup_registration(main, uid)
    main._auth.revoke_service_token(uid)
