"""H9 security residual tests: production log WS auth and POST CSRF logout."""

import asyncio
import hashlib
import json
import logging
import time
from collections import UserDict
from types import MappingProxyType
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from utils.models import UserRegistration


VIEWER_PASSWORD = 'Viewer pass 123!'
SESSION_MARKER = 'h9-invalid-session-marker'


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
        repo_token='h9-reg-secret-token',
        access_token='h9-access-secret-token',
        email='h9-reg@example.invalid',
        notification_email='h9-notify@example.invalid',
        created_at='2026-01-01T10:00:00+00:00',
    )
    main.user_registrations[uid] = reg
    main._registration_owners[uid] = owner
    return reg


def _cleanup_registration(main, uid):
    main.user_registrations.pop(uid, None)
    main._registration_owners.pop(uid, None)
    main.user_repos.pop(uid, None)
    main.manager.log_buffers.pop(uid, None)
    main.manager._has_errors.pop(uid, None)
    main.manager.websockets.pop(uid, None)
    main.manager.active_connections.pop(uid, None)
    for metadata in (main.manager.service_tokens,
                     main.manager.service_users,
                     main.manager.service_ids):
        for ws in [key for key, value in metadata.items()
                   if value == uid or
                   (metadata is main.manager.service_ids and value == uid)]:
            metadata.pop(ws, None)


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


def _admin_session(main):
    user = main._auth.get_user_by_username('admin')
    assert user is not None
    return user, main._auth.create_session(user)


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


def _login_local(client, username='admin', password='admin'):
    response = client.post('/login', data={
        'username': username, 'password': password,
    }, follow_redirects=False)
    assert response.status_code == 302
    return client.cookies.get('session_token')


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


@pytest.mark.asyncio
async def test_production_log_ws_rejection_and_ownership_matrix(
        offline_server, monkeypatch):
    import main
    main = _production(offline_server, monkeypatch)
    admin = main._auth.get_user_by_username('admin')
    admin_token = main._auth.create_session(admin)
    viewer_name = 'h9-viewer-account'
    _, viewer_token = _session(main, viewer_name)
    revoked_user, revoked_token = _session(main, 'h9-revoked-account')
    main._auth.delete_session(revoked_token)
    disabled_user, disabled_token = _session(main, 'h9-disabled-account')
    conn = main._auth._conn()
    try:
        conn.execute('UPDATE users SET disabled = 1 WHERE username = ?',
                     ('h9-disabled-account',))
        conn.commit()
    finally:
        conn.close()
    _, expired_token = _session(main, 'h9-expired-account')

    admin_uid = 'h9-admin-svc'
    owned_uid = 'h9-viewer-owned'
    named_uid = viewer_name
    other_uid = 'h9-other-svc'
    empty_uid = 'h9-empty-owner'
    unregistered = 'h9-unregistered'
    _add_registration(main, admin_uid, owner='admin')
    _add_registration(main, owned_uid, owner=viewer_name)
    _add_registration(main, named_uid, owner=viewer_name)
    _add_registration(main, other_uid, owner='other-owner')
    _add_registration(main, empty_uid, owner='')
    uids = [admin_uid, owned_uid, named_uid, other_uid, empty_uid]
    cookie_admin = {'Cookie': f'session_token={admin_token}'}
    cookie_viewer = {'Cookie': f'session_token={viewer_token}'}
    origin_ok = {'Origin': 'https://testserver', **cookie_admin}
    broadcast = AsyncMock()
    monkeypatch.setattr(main.manager, 'broadcast_dashboard', broadcast)
    try:
        with TestClient(main.app, base_url='https://testserver') as client:
            rejections = [
                (admin_uid, {'Origin': 'https://testserver'}),
                (admin_uid, {'Cookie': f'session_token={SESSION_MARKER}'}),
                (admin_uid, {'Authorization': 'Basic abc'}),
                (admin_uid, {'Authorization': 'Bearer '}),
                (admin_uid, {'Origin': 'https://evil.example',
                             **cookie_admin}),
                (admin_uid, {'Origin': 'null', **cookie_admin}),
                (unregistered, cookie_admin),
                (other_uid, cookie_viewer),
                (empty_uid, cookie_viewer),
                (admin_uid, cookie_viewer),
                (unregistered, cookie_viewer),
                (admin_uid,
                 {'Cookie': f'session_token={revoked_token}'}),
                (admin_uid,
                 {'Cookie': f'session_token={disabled_token}'}),
            ]
            for uid, headers in rejections:
                _ws_rejected(client, uid, headers)
                assert uid not in main.manager.websockets
                assert uid not in main.manager.active_connections
                assert uid not in main.manager.service_ids.values()
            old_now = main._auth._now
            main._auth._now = lambda: 10 ** 12
            try:
                _ws_rejected(client, admin_uid, {
                    'Origin': 'https://testserver',
                    'Cookie': f'session_token={expired_token}'})
            finally:
                main._auth._now = old_now
            assert admin_uid not in main.manager.websockets
            assert admin_uid not in main.manager.service_ids.values()
            _ws_rejected(
                client, admin_uid,
                query=f'?token={admin_token}')
            assert admin_uid not in main.manager.websockets
            assert any(uid not in main.manager.log_buffers
                       for uid in (admin_uid, unregistered))
            assert broadcast.await_count == 0
            # Accepted cookie/no-Origin and Bearer/valid-Origin connections.
            for headers in (cookie_admin, origin_ok,
                            {'Origin': 'https://testserver',
                             'Authorization': f'Bearer {admin_token}'}):
                with client.websocket_connect(
                        f'/ws/logs/{admin_uid}', headers=headers) as ws:
                    assert admin_uid in main.manager.websockets
                    socket = main.manager.websockets[admin_uid]
                    assert main.manager.service_users[socket] == 'admin'
                    assert main.manager.service_ids[socket] == admin_uid
                    assert main.manager.service_tokens[socket] == _hash(admin_token)
            for uid in (owned_uid, named_uid):
                headers = {'Origin': 'https://testserver', **cookie_viewer}
                with client.websocket_connect(
                        f'/ws/logs/{uid}', headers=headers) as ws:
                    assert uid in main.manager.websockets
                    assert main.manager.service_users[
                        main.manager.websockets[uid]] == viewer_name
            # No connection event / maps side effects from rejected handshakes
            # are left behind; accepted sockets clean maps on context exit.
            assert admin_uid not in main.manager.websockets
            assert owned_uid not in main.manager.websockets
            assert named_uid not in main.manager.websockets
    finally:
        for uid in uids:
            _cleanup_registration(main, uid)
        main._auth.delete_session(admin_token)
        main._auth.delete_session(viewer_token)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'duplicate_auth',
    'blank_auth_cookie',
    'basic_with_cookie',
    'malformed_bearer_cookie',
    'expired_bearer_cookie',
])
async def test_production_log_ws_header_edge_cases(offline_server, monkeypatch,
                                                   case):
    import main
    main = _production(offline_server, monkeypatch)
    admin = main._auth.get_user_by_username('admin')
    admin_token = main._auth.create_session(admin)
    uid = f'h9-header-edge-{case}'
    _add_registration(main, uid, owner='admin')
    raw = []
    cookies = {}
    try:
        if case == 'duplicate_auth':
            raw = [(b'authorization',
                    f'Bearer {admin_token}'.encode('latin-1')),
                   (b'authorization',
                    f'Bearer {admin_token}'.encode('latin-1'))]
        elif case == 'blank_auth_cookie':
            raw = [(b'authorization', b'')]
            cookies = {'session_token': admin_token}
        elif case == 'basic_with_cookie':
            raw = [(b'authorization', b'Basic abc')]
            cookies = {'session_token': admin_token}
        elif case == 'malformed_bearer_cookie':
            raw = [(b'authorization', b'Bearer bad token')]
            cookies = {'session_token': admin_token}
        old_now = main._auth._now
        if case == 'expired_bearer_cookie':
            _, expired = _session(main, 'h9-header-expired')
            main._auth._now = lambda: 10 ** 12
            raw = [(b'authorization', f'Bearer {expired}'.encode('latin-1'))]
            cookies = {'session_token': admin_token}
        fake = FakeSocket(headers=FakeHeaders(raw=raw), cookies=cookies)
        try:
            await main.websocket_logs(fake, uid)
        finally:
            main._auth._now = old_now
        assert fake.accepted is False
        assert fake.closed == [1008]
        assert uid not in main.manager.websockets
        assert uid not in main.manager.active_connections
        assert uid not in main.manager.log_buffers
        assert uid not in main.manager.service_ids.values()
    finally:
        main._auth.delete_session(admin_token)
        _cleanup_registration(main, uid)


@pytest.mark.asyncio
async def test_production_log_ws_revalidates_during_accept_handshake(
        offline_server, monkeypatch):
    import main
    main = _production(offline_server, monkeypatch)
    viewer_name = 'h9-handshake-viewer'
    _, token = _session(main, viewer_name)
    uid = 'h9-handshake-svc'
    _add_registration(main, uid, owner=viewer_name)
    try:
        def revoke_session():
            main._auth.delete_session(token)

        fake = FakeSocket(
            headers=FakeHeaders(raw=[
                (b'host', b'testserver'),
                (b'origin', b'https://testserver'),
                (b'authorization', f'Bearer {token}'.encode('latin-1')),
            ]),
            on_accept=revoke_session)
        await main.websocket_logs(fake, uid)
        assert fake.accepted is True
        assert fake.closed == [1008]
        assert uid not in main.manager.websockets
        assert uid not in main.manager.log_buffers
        assert uid not in main.manager.active_connections
        assert uid not in main.manager.service_ids.values()

        # Ownership loss during accept also rejects synchronously.
        _, token2 = _session(main, viewer_name)
        fake2 = FakeSocket(
            headers=FakeHeaders(raw=[
                (b'host', b'testserver'),
                (b'origin', b'https://testserver'),
                (b'authorization', f'Bearer {token2}'.encode('latin-1')),
            ]),
            on_accept=lambda: main.user_registrations.pop(uid, None))
        await main.websocket_logs(fake2, uid)
        assert fake2.accepted is True and fake2.closed == [1008]
        assert uid not in main.manager.websockets
        assert uid not in main.manager.service_ids.values()
        main._auth.delete_session(token2)
    finally:
        _cleanup_registration(main, uid)


def test_production_logout_csrf_matrix_cookie_and_revocation(
        offline_server, monkeypatch):
    import main
    main = _production(offline_server, monkeypatch)
    uid = 'h9-logout-svc'
    _add_registration(main, uid, owner='admin')
    published = []
    monkeypatch.setattr(main.manager, '_publish',
                        lambda kind, payload: published.append((kind, payload)))
    broadcast = AsyncMock()
    monkeypatch.setattr(main.manager, 'broadcast_dashboard', broadcast)
    try:
        with TestClient(main.app, base_url='https://testserver') as client:
            csrf, token = _login_prod(client)
            published.clear()
            headers = {'Origin': 'https://testserver',
                       'Cookie': f'session_token={token}'}
            with client.websocket_connect('/ws/dashboard',
                                          headers=headers) as dash:
                with client.websocket_connect(f'/ws/logs/{uid}',
                                              headers=headers) as svc:
                    assert main.manager.service_tokens
                    assert client.get('/logout', follow_redirects=False).status_code == 405
                    assert main._auth.get_session(token) is not None
                    assert client.cookies.get('session_token') == token

                    for data, content, extra_headers in (
                        ({}, None, None),
                        ({'csrf_token': 'bad'}, None, None),
                        ({'csrf_token': ''}, None, None),
                    ):
                        resp = client.post(
                            '/logout', data=data, content=content,
                            headers=extra_headers, follow_redirects=False)
                        assert resp.status_code == 403
                        assert 'Invalid CSRF token' in resp.text
                        assert main._auth.get_session(token) is not None
                        assert client.cookies.get('session_token') == token
                        assert client.cookies.get('csrf_token') == csrf

                    url_dup = ('csrf_token=' + csrf + '&csrf_token=' + csrf)
                    resp = client.post(
                        '/logout', content=url_dup.encode(),
                        headers={'content-type':
                                 'application/x-www-form-urlencoded'},
                        follow_redirects=False)
                    assert resp.status_code == 403
                    url_mixed = ('csrf_token=' + csrf + '&csrf_token=bad')
                    resp = client.post(
                        '/logout', content=url_mixed.encode(),
                        headers={'content-type':
                                 'application/x-www-form-urlencoded'},
                        follow_redirects=False)
                    assert resp.status_code == 403
                    boundary = '----h9multipart'
                    multipart = (
                        f'--{boundary}\r\n'
                        'Content-Disposition: form-data; name="csrf_token"\r\n\r\n'
                        f'{csrf}\r\n'
                        f'--{boundary}\r\n'
                        'Content-Disposition: form-data; name="csrf_token"\r\n\r\n'
                        f'bad\r\n'
                        f'--{boundary}--\r\n').encode()
                    resp = client.post(
                        '/logout', content=multipart,
                        headers={'content-type':
                                 f'multipart/form-data; boundary={boundary}'},
                        follow_redirects=False)
                    assert resp.status_code == 403
                    resp = client.post(
                        '/logout', headers={'X-CSRF-Token': csrf},
                        follow_redirects=False)
                    assert resp.status_code == 403
                    resp = client.post(
                        '/logout', content=b'not-multipart',
                        headers={'content-type': 'multipart/form-data'},
                        follow_redirects=False)
                    assert resp.status_code == 403
                    assert main._auth.get_session(token) is not None
                    assert main.manager.dashboard_sockets
                    assert main.manager.service_tokens
                    assert published == []

                    # Valid logout clears session/cookies, closes both sockets,
                    # publishes hash only, and preserves log buffers.
                    log_before = len(main.manager.log_buffers.get(uid, []))
                    logout = client.post(
                        '/logout', data={'csrf_token': csrf},
                        follow_redirects=False)
                    assert logout.status_code == 302
                    set_cookie = '; '.join(
                        logout.headers.get_list('set-cookie')).lower()
                    assert 'session_token=' in set_cookie
                    assert 'max-age=0' in set_cookie and 'path=/' in set_cookie
                    assert 'httponly' in set_cookie and 'samesite=lax' in set_cookie
                    assert 'secure' in set_cookie and 'domain=' not in set_cookie
                    assert main._auth.get_session(token) is None
                    assert main.manager.dashboard_sockets == []
                    assert main.manager.websockets == {}
                    assert main.manager.service_tokens == {}
                    assert main.manager.service_users == {}
                    assert main.manager.service_ids == {}
                    assert uid in main.manager.log_buffers
                    assert len(main.manager.log_buffers.get(uid, [])) == log_before
                    assert len(published) == 1
                    kind, payload = published[0]
                    assert kind == 'close_dashboard_tokens'
                    assert payload['token_hashes'] == [_hash(token)]
                    assert token not in json.dumps(published)
                    assert not any(
                        call.args and isinstance(call.args[0], dict)
                        and call.args[0].get('type') == 'disconnection'
                        for call in broadcast.await_args_list)
                    # No session but valid CSRF still redirects and clears.
                    csrf_after = client.cookies.get('csrf_token')
                    again = client.post(
                        '/logout', data={'csrf_token': csrf_after},
                        follow_redirects=False)
                    assert again.status_code == 302
                    assert main._auth.get_session(token) is None
    finally:
        _cleanup_registration(main, uid)


def test_template_logout_form_and_css(offline_server, monkeypatch):
    import main
    main, _, _ = offline_server
    with TestClient(main.app) as client:
        _login_local(client)
        page = client.get('/')
        assert page.status_code == 200
        text = page.text
        assert '<form method="post" action="/logout" class="logout-form">' in text
        assert '<input type="hidden" name="csrf_token" value="">' in text
        assert 'href="/logout"' not in text
        assert 'class="sidebar-link logout-button"' in text
    css = (main._STATIC_DIR / 'css' / 'style.css').read_text(encoding='utf-8')
    assert '.logout-form' in css and '.logout-button' in css
    main = _production(offline_server, monkeypatch)
    with TestClient(main.app, base_url='https://testserver') as client:
        csrf, _ = _login_prod(client)
        page = client.get('/')
        assert page.status_code == 200
        assert ('<input type="hidden" name="csrf_token" value="' + csrf + '">'
                in page.text)
        assert 'href="/logout"' not in page.text


def test_trusted_local_logout_post_permissive_and_unbound_socket(
        offline_server):
    import main
    main, _, _ = offline_server
    uid = 'h9-local-logout-svc'
    _add_registration(main, uid, owner='admin')
    try:
        with TestClient(main.app) as client:
            token = _login_local(client)
            with client.websocket_connect(f'/ws/logs/{uid}') as ws:
                socket = main.manager.websockets[uid]
                assert socket not in main.manager.service_tokens
                assert client.get('/logout', follow_redirects=False).status_code == 405
                assert main._auth.get_session(token) is not None
                assert main.manager.websockets.get(uid) is socket
                resp = client.post('/logout', follow_redirects=False)
                assert resp.status_code == 302
                assert main._auth.get_session(token) is None
                assert main.manager.websockets.get(uid) is socket
                assert socket in main.manager.websockets.values()
            assert client.get('/logout', follow_redirects=False).status_code == 405
            # Permissive even with no session and duplicate/noisy form data.
            resp = client.post(
                '/logout', content=b'csrf_token=one&csrf_token=two',
                headers={'content-type': 'application/x-www-form-urlencoded'},
                follow_redirects=False)
            assert resp.status_code == 302
    finally:
        _cleanup_registration(main, uid)


@pytest.mark.asyncio
async def test_service_socket_revocation_helpers_replacement_and_remote(
        offline_server, monkeypatch):
    import main
    main, _, _ = offline_server
    uid = 'h9-revoke-svc'
    _add_registration(main, uid, owner='alice')
    token_a = 'h9-token-a-secret'
    token_b = 'h9-token-b-secret'
    try:
        # Helper edge cases: empty/non-string/username vs service id.
        unchanged = FakeSocket()
        main.manager.register_connection(
            unchanged, uid, username='bob', token='h9-bob-token')
        same_service_id = FakeSocket()
        main.manager.register_connection(
            same_service_id, 'alice', username='bob',
            token='{{SECRET_h9sameid}}')
        await main.manager.close_service_for('')
        await main.manager.close_service_for(123)
        await main.manager.close_service_for('alice')
        await main.manager.close_service_for_token_hashes(token_a)
        await main.manager.close_service_for_token_hashes({'a': 1})
        await main.manager.close_service_for_token_hashes(
            MappingProxyType({_hash(token_a): 1}))
        await main.manager.close_service_for_token_hashes(
            UserDict({_hash(token_a): 1}))
        await main.manager.close_service_for_token_hashes(None)
        assert unchanged.closed == []
        assert same_service_id.closed == []
        assert unchanged in main.manager.service_tokens
        assert same_service_id in main.manager.service_tokens
        main.manager.disconnect('alice', same_service_id)
        main.manager.disconnect(uid, unchanged)
        assert unchanged not in main.manager.service_users

        # Replacement cleanup and token-bound revocation isolation.
        sock_a = FakeSocket()
        sock_b = FakeSocket()
        previous, _ = main.manager.register_connection(
            sock_a, uid, username='alice', token=token_a)
        assert previous is None
        previous, _ = main.manager.register_connection(
            sock_b, uid, username='alice', token=token_b)
        assert previous is sock_a
        assert sock_a not in main.manager.service_tokens
        assert sock_a not in main.manager.service_users
        assert sock_a not in main.manager.service_ids
        assert main.manager.service_tokens[sock_b] == _hash(token_b)
        await main.manager.close_service_for_token_hashes({_hash(token_a)})
        assert sock_b.closed == []
        assert main.manager.websockets.get(uid) is sock_b
        await main.manager.close_service_for_token_hashes({_hash(token_b)})
        assert sock_b.closed == [1008]
        assert main.manager.websockets == {}
        assert main.manager.service_tokens == {}
        assert main.manager.service_users == {}
        assert main.manager.service_ids == {}
        assert uid in main.manager.log_buffers

        # Remote event closes both dashboard and service sockets, malformed
        # payloads are ignored.
        dash = FakeSocket()
        svc = FakeSocket()
        await main.manager.add_dashboard(dash, username='alice', token=token_a)
        main.manager.register_connection(
            svc, uid, username='alice', token=token_a)
        await main._apply_remote_event(
            'close_dashboard_tokens', {'token_hashes': 'bad'})
        assert dash.closed == [] and svc.closed == []
        await main._apply_remote_event(
            'close_dashboard_tokens', {'token_hashes': [_hash(token_a)]})
        assert dash.closed == [1008] and svc.closed == [1008]
        assert main.manager.dashboard_sockets == []
        assert main.manager.websockets == {}
        assert main.manager.service_tokens == {}
        assert uid in main.manager.log_buffers
    finally:
        _cleanup_registration(main, uid)


def test_signup_closure_uses_injected_bound_metadata(offline_server, monkeypatch):
    import main
    main, _, _ = offline_server
    username = 'h9-signup-bound'
    bound = FakeSocket()
    main.manager.register_connection(
        bound, 'h9-signup-service', username=username, token='h9-signup-token')
    try:
        with TestClient(main.app) as client:
            resp = client.post(
                '/signup',
                data={'username': username, 'password': 'Signup pass 123!'},
                follow_redirects=False)
            assert resp.status_code == 302
            assert bound.closed == [1008]
            assert main.manager.service_tokens == {}
            assert main.manager.service_users == {}
            assert main.manager.service_ids == {}
            assert 'h9-signup-service' in main.manager.log_buffers
        assert bound.closed == [1008]
        assert main.manager.service_tokens == {}
    finally:
        _cleanup_registration(main, 'h9-signup-service')
        user = main._auth.get_user_by_username(username)
        if user is not None:
            main._auth.delete_user(user.id)


def test_login_rotation_and_user_delete_close_bound_service_sockets(
        offline_server, monkeypatch):
    import main
    main = _production(offline_server, monkeypatch)
    uid = 'h9-rotation-svc'
    viewer_name = 'h9-rotation-viewer'
    _add_registration(main, uid, owner=viewer_name)
    published = []
    monkeypatch.setattr(main.manager, '_publish',
                        lambda kind, payload: published.append((kind, payload)))
    try:
        with TestClient(main.app, base_url='https://testserver') as first:
            _csrf, first_token = _login_prod(first)
            headers = {'Origin': 'https://testserver',
                       'Cookie': f'session_token={first_token}'}
            with first.websocket_connect(f'/ws/logs/{uid}',
                                         headers=headers) as ws:
                assert main.manager.service_tokens
                with TestClient(main.app,
                                base_url='https://testserver') as second:
                    _login_prod(second)
                assert main.manager.websockets == {}
                assert main.manager.service_tokens == {}
                assert any(_hash(first_token) in payload.get('token_hashes', [])
                           for _, payload in published)
                assert first_token not in json.dumps(published)
        # User deletion closes bound viewer service sockets by username/hash.
        viewer, viewer_token = _session(main, viewer_name)
        _add_registration(main, 'h9-delete-svc', owner=viewer_name)
        svc = FakeSocket()
        main.manager.register_connection(
            svc, 'h9-delete-svc', username=viewer_name, token=viewer_token)
        with TestClient(main.app, base_url='https://testserver') as admin:
            csrf, _admin_token = _login_prod(admin)
            response = admin.delete(
                f'/api/v1/users/{viewer_name}',
                headers={'X-CSRF-Token': csrf})
        assert response.status_code == 200
        assert svc.closed == [1008]
        assert main.manager.websockets == {}
        assert main.manager.service_tokens == {}
        assert main._auth.get_session(viewer_token) is None
    finally:
        _cleanup_registration(main, uid)
        _cleanup_registration(main, 'h9-delete-svc')


def test_lifespan_shutdown_clears_service_metadata_maps(offline_server):
    import main
    main, _, _ = offline_server
    main.manager.service_tokens[FakeSocket()] = 'hash'
    main.manager.service_users[FakeSocket()] = 'user'
    main.manager.service_ids[FakeSocket()] = 'service'
    with TestClient(main.app):
        pass
    assert main.manager.service_tokens == {}
    assert main.manager.service_users == {}
    assert main.manager.service_ids == {}
    assert main.manager.dashboard_sockets == []
    assert main.manager.dashboard_users == {}
    assert main.manager.dashboard_tokens == {}
    assert main.manager.websockets == {}
    assert main.manager.active_connections == {}


def test_rejection_and_revocation_logs_and_events_do_not_leak_tokens(
        offline_server, monkeypatch, caplog):
    import main
    main = _production(offline_server, monkeypatch)
    caplog.set_level(logging.INFO)
    uid = 'h9-privacy-svc'
    _add_registration(main, uid, owner='admin')
    origin_marker = 'https://secret-origin-marker.invalid'
    auth_marker = 'h9-secret-auth-marker'
    published = []
    monkeypatch.setattr(main.manager, '_publish',
                        lambda kind, payload: published.append((kind, payload)))
    admin = main._auth.get_user_by_username('admin')
    token = main._auth.create_session(admin)
    monkeypatch.setattr(main, 'analyze_error', AsyncMock(
        return_value={'status': 'completed', 'report_id': 'aaaabbbbcccc'}))
    try:
        with TestClient(main.app, base_url='https://testserver') as client:
            _ws_rejected(client, uid, {
                'Origin': 'https://testserver',
                'Cookie': f'session_token={SESSION_MARKER}'})
            _ws_rejected(client, uid, {
                'Origin': origin_marker,
                'Authorization': f'Bearer {token}'})
            _ws_rejected(client, uid, {
                'Origin': 'https://testserver',
                'Authorization': f'Bearer {auth_marker}',
                'Cookie': f'session_token={token}'})
            csrf, session_token = _login_prod(client)
            headers = {'Origin': 'https://testserver',
                       'Cookie': f'session_token={session_token}'}
            with client.websocket_connect(f'/ws/logs/{uid}',
                                          headers=headers) as ws:
                ws.send_json({
                    'level': 'ERROR', 'user_id': uid,
                    'message': 'tok_privacy_ws private@example.invalid',
                    'source_file': 'processor.py'})
                assert ws.receive_json()['type'] == 'error_received'
                response = client.post(
                    '/logout', data={'csrf_token': csrf},
                    follow_redirects=False)
                assert response.status_code == 302
                assert session_token not in response.text
            jobs = main.get_job_store().list_jobs(kind=main.ANALYSIS_JOB_KIND)
            assert jobs
            for job in jobs:
                for value in (
                        job.subject_id, job.idempotency_key or '',
                        job.payload_json, job.progress_json,
                        job.result_json, job.last_error):
                    for marker in (SESSION_MARKER, origin_marker, auth_marker,
                                   token, session_token):
                        assert marker not in value
        logs = '\n'.join(
            record.getMessage() for record in caplog.records
            if record.name in ('server', 'email_service'))
        for marker in (SESSION_MARKER, origin_marker, auth_marker,
                       token, session_token):
            assert marker not in logs
            assert marker not in json.dumps(published)
        assert any(_hash(session_token) in payload.get('token_hashes', [])
                   for _, payload in published)
        assert main.manager.service_tokens == {}
    finally:
        _cleanup_registration(main, uid)
        main._auth.delete_session(token)
