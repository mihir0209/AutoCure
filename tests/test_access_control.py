"""H2b production access control, CSRF/CORS and viewer provisioning tests."""

import base64
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from access_control import (
    SAFE_METHODS, csrf_fetch_script, csrf_matches, generate_csrf_token,
    is_admin_only, is_api_path, is_docs_path, is_public_path,
    parse_cookie_secure, parse_cors_origins, report_id_from_path,
    service_id_from_path, valid_service_id, valid_websocket_origin,
    validate_account_credentials,
)
from config import ServerConfig, SystemConfig, load_config
from utils.models import LogEntry, UserRegistration


ROOT = Path(__file__).resolve().parents[1]
TEST_TOKEN_KEY = base64.urlsafe_b64encode(b"0" * 32).decode("ascii")
H2B_KEYS = {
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
    env = {key: value for key, value in os.environ.items() if key.upper() not in H2B_KEYS}
    env.update(PYTHON_DOTENV_DISABLED='1', PYTHONDONTWRITEBYTECODE='1', **values)
    return env


def _production(offline_server, monkeypatch):
    main, github, repo = offline_server
    monkeypatch.setattr(main, 'PROFILE', 'production')
    monkeypatch.setattr(main, 'COOKIE_SECURE', True)
    return main, github, repo


def _login(client, username, password):
    client.cookies.clear()
    page = client.get('/login')
    assert page.status_code == 200, page.text
    csrf = client.cookies.get('csrf_token')
    assert csrf
    response = client.post('/login', data={
        'username': username, 'password': password, 'csrf_token': csrf,
    }, follow_redirects=False)
    assert response.status_code == 302, response.text
    return csrf, response


def test_cors_defaults_and_validation(monkeypatch):
    assert parse_cors_origins(None, 'trusted-local') == ['*']
    assert parse_cors_origins('', 'trusted-local') == ['*']
    assert parse_cors_origins(' , ', 'trusted-local') == ['*']
    assert parse_cors_origins(None, 'production') == []
    assert parse_cors_origins(' * ', 'trusted-local') == ['*']
    assert parse_cors_origins(
        'https://Example.com:443, https://example.com:443, http://localhost:8000',
        'production',
    ) == ['https://example.com:443', 'http://localhost:8000']
    for bad in ('*', 'https://example.com/path', 'https://example.com?x',
                'https://example.com#x', 'https://user@example.com',
                'https://*.example.com', 'ftp://example.com', 'http://example.com',
                'http://localhost.evil.com', 'https://example.com:99999',
                'https://example.com/', 'https://example.com:0'):
        with pytest.raises(ValueError):
            parse_cors_origins(bad, 'production')
    with pytest.raises(ValueError, match='explicit origins'):
        parse_cors_origins(123, 'production')
    assert ServerConfig().cors_origins == []
    assert SystemConfig().cookie_secure is True
    for key in ('AUTOCURE_PROFILE', 'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv('AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD', raising=False)
    monkeypatch.setenv('AUTOCURE_TOKEN_KEY', TEST_TOKEN_KEY)
    default = load_config()
    assert default.profile == 'production' and default.server.cors_origins == []
    assert default.cookie_secure is True
    monkeypatch.setenv('AUTOCURE_PROFILE', 'trusted-local')
    local = load_config()
    assert local.server.cors_origins == ['*'] and local.cookie_secure is False
    monkeypatch.setenv('AUTOCURE_PROFILE', 'production')
    monkeypatch.setenv('CORS_ORIGINS', 'https://allowed.example')
    monkeypatch.setenv('AUTOCURE_COOKIE_SECURE', '0')
    explicit = load_config()
    assert explicit.server.cors_origins == ['https://allowed.example']
    assert explicit.cookie_secure is False


def test_cookie_csrf_and_policy_helpers():
    assert parse_cookie_secure(None, 'production') is True
    assert parse_cookie_secure('', 'trusted-local') is False
    assert parse_cookie_secure('1', 'trusted-local') is True
    assert parse_cookie_secure(' 0 ', 'production') is False
    for bad in ('yes', '2', 1):
        with pytest.raises(ValueError):
            parse_cookie_secure(bad, 'production')
    token = generate_csrf_token()
    assert isinstance(token, str) and len(token) >= 32
    assert csrf_matches(token, token) and not csrf_matches(token, token + 'x')
    assert csrf_matches('é', 'é') and not csrf_matches('é', 'e')
    for left, right in ((None, None), ('', ''), ('x', None), (1, 1), ('x', 'x ')):
        assert csrf_matches(left, right) is False
    assert is_public_path('/health') and is_public_path('/ws/logs/x') is False
    assert is_public_path('/static/app.js') and is_public_path('/api/v1/webhook/github')
    assert is_docs_path('/docs') and is_docs_path('/api/v1/openapi.json')
    assert is_docs_path('/redoc') and is_docs_path('/openapi.json')
    assert is_api_path('/languages') and is_api_path('/upload/zip') and is_api_path('/parse/code')
    assert is_api_path('/api/v1/status') and not is_api_path('/')
    assert is_admin_only('GET', '/api/v1/logs/server')
    assert is_admin_only('HEAD', '/api/v1/logs/server')
    for method, path in [('POST', '/api/v1/register'), ('POST', '/api/v1/users'),
                         ('DELETE', '/api/v1/users/x'), ('POST', '/api/v1/repo/x/sync'),
                         ('POST', '/api/v1/repo/x/apply-fix'), ('POST', '/api/v1/fix/apply/x'),
                         ('POST', '/api/v1/review/x/branch'), ('POST', '/api/v1/review/x/pr'),
                         ('DELETE', '/upload/zip'), ('PUT', '/upload/file'),
                         ('PATCH', '/parse/code'), ('DELETE', '/api/v1/parse/code'),
                         ('DELETE', '/api/v1/parse/file'), ('DELETE', '/api/v1/visualize/repo'),
                         ('DELETE', '/api/v1/repo/x/ast'), ('POST', '/api/v1/unknown')]:
        assert is_admin_only(method, path) is True
    for method, path in [('GET', '/api/v1/status'), ('POST', '/upload/zip'),
                         ('POST', '/upload/file'), ('POST', '/parse/code'),
                         ('POST', '/api/v1/parse/code'), ('POST', '/api/v1/parse/file'),
                         ('POST', '/api/v1/visualize/repo'), ('POST', '/api/v1/repo/x/ast')]:
        assert is_admin_only(method, path) is False
    assert service_id_from_path('/api/v1/user/svc') == 'svc'
    assert service_id_from_path('/api/v1/repo/svc/status') == 'svc'
    assert service_id_from_path('/api/v1/repo/svc/ast') == 'svc'
    assert service_id_from_path('/api/v1/logs/svc') == 'svc'
    assert service_id_from_path('/api/v1/fix/apply/svc') == 'svc'
    assert service_id_from_path('/api/v1/review/svc/pr') == 'svc'
    assert service_id_from_path('/api/v1/repos/registered') is None
    assert service_id_from_path('/api/v1/users') is None
    assert report_id_from_path('/api/v1/reports/abc') == 'abc'
    assert report_id_from_path('/api/v1/reports/abc/view') == 'abc'
    assert report_id_from_path('/api/v1/reports/abc/proposals') == 'abc'
    assert report_id_from_path('/api/v1/reports/stats') is None
    assert report_id_from_path('/api/v1/reports') is None
    script = csrf_fetch_script()
    for marker in ('X-CSRF-Token', 'location.origin', 'Headers', '.href', '.url', 'String(input)'):
        assert marker in script
    assert valid_service_id('inventory-svc') and not valid_service_id('</script>')


def test_account_credentials_and_websocket_origin():
    assert validate_account_credentials('  alice  ', 'a' * 12) == ('alice', 'a' * 12)
    assert validate_account_credentials('alice', 'a' * 256) == ('alice', 'a' * 256)
    for username, password in [
        ('alice', 'a' * 11), ('alice', 'b' * 257), ('ab', 'a' * 12),
        ('a' * 65, 'a' * 12), ('bad user', 'a' * 12), ('bad!user', 'a' * 12),
        ('alice', 'ALICE'), ('admin', 'Strong pass 123!'), (' Admin ', 'Strong pass 123!'),
        (None, 'Strong pass 123!'), ('alice', None), (['a'], 'Strong pass 123!'),
    ]:
        with pytest.raises(ValueError, match='Invalid username or password policy') as exc:
            validate_account_credentials(username, password)
        assert str(password) not in str(exc.value)
    assert valid_websocket_origin(None, 'example.com')
    assert valid_websocket_origin('', 'example.com')
    assert valid_websocket_origin('https://example.com', 'example.com')
    assert valid_websocket_origin('https://example.com', 'example.com')
    assert valid_websocket_origin('http://example.com', 'example.com')
    assert valid_websocket_origin('https://example.com', 'example.com:443')
    assert valid_websocket_origin('http://example.com', 'example.com:80')
    for origin, host in [
        ('https://example.com', 'example.com:80'),
        ('http://example.com', 'example.com:443'),
        ('https://example.com', 'other.example'),
        ('null', 'example.com'), ('ws://example.com', 'example.com'),
        ('https://example.com/path', 'example.com'),
        ('https://example.com?x=1', 'example.com'),
        ('https://example.com#x', 'example.com'),
        ('https://user@example.com', 'example.com'),
        ('https://example.com', 'user@example.com'),
        ('https://example.com', 'example.com/path'),
        ('https://example.com:99999', 'example.com'),
        ('https://example.com', 'example.com:bad'),
        ('https://example.com ', 'example.com'),
        ('https://example.com', ''),
    ]:
        assert valid_websocket_origin(origin, host) is False


def test_documented_package_import_entrypoint(tmp_path):
    env = _clean_env(AUTOCURE_DATA_ROOT=str(tmp_path), DB_TYPE='sqlite', AI_PROVIDER='mock',
                     AUTOCURE_PROFILE='trusted-local')
    result = subprocess.run(
        [sys.executable, '-B', '-c', 'import src.main as m; print(m.PROFILE)'],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert 'trusted-local' in result.stdout


def test_env_scrub_conformance(tmp_path, monkeypatch):
    conftest_probe = (
        "import importlib.util, os\n"
        f"spec = importlib.util.spec_from_file_location('h2b_conftest', "
        f"{str(ROOT / 'tests' / 'conftest.py')!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "assert os.environ['AUTOCURE_PROFILE'] == 'trusted-local'\n"
        "assert os.environ['AUTOCURE_WS'] == 'ws://preserved'\n"
        "assert not [k for k in os.environ if k.upper() in {'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE', 'AUTOCURE_TOKEN_KEY', 'AUTOCURE_TOKEN_KEY_PREVIOUS'}]\n"
        "module._root.cleanup()\n"
    )
    env = _clean_env()
    env.update({
        'AUTOCURE_PROFILE': 'production', 'CORS_ORIGINS': 'https://evil.example',
        'aUtOcUrE_CoOkIe_SeCuRe': '1', 'AUTOCURE_WS': 'ws://preserved',
        'AUTOCURE_TOKEN_KEY': 'tok-value-1',
        'aUtOcUrE_ToKeN_KeY_PrEvIoUs': 'tok-prev-value-2',
    })
    probe = subprocess.run([sys.executable, '-I', '-B', '-c', conftest_probe], cwd=tmp_path,
                           env=env, capture_output=True, text=True, timeout=60)
    assert probe.returncode == 0, probe.stderr
    child_env = __import__('scripts.verify', fromlist=['_child_environment'])._child_environment(tmp_path)
    assert child_env['AUTOCURE_PROFILE'] == 'trusted-local'
    assert not {k.upper() for k in child_env} & (H2B_KEYS - {'AUTOCURE_PROFILE'})
    worker_code = (
        "import os, sys; from pathlib import Path; "
        f"sys.path.insert(0, {str(ROOT)!r}); "
        "from integration.worker import isolated_environment; "
        "os.environ.update(CORS_ORIGINS='https://evil.example', AUTOCURE_COOKIE_SECURE='1', "
        "aUtOcUrE_CoOkIe_SeCuRe='1', AUTOCURE_TOKEN_KEY='tok-value-1', "
        "aUtOcUrE_ToKeN_KeY_PrEvIoUs='tok-prev-value-2', "
        "AUTOCURE_MAX_REQUEST_BYTES='999999999', aUtOcUrE_MaX_ZiP_EnTrIeS='1'); "
        f"ctx = isolated_environment(Path({str(tmp_path)!r})); ctx.__enter__(); "
        "assert os.environ['AUTOCURE_PROFILE'] == 'trusted-local'; "
        "assert not [k for k in os.environ if k.upper() in {'CORS_ORIGINS', 'AUTOCURE_COOKIE_SECURE', 'AUTOCURE_MAX_REQUEST_BYTES', 'AUTOCURE_MAX_ZIP_ENTRIES'}]; "
        "assert os.environ['AUTOCURE_TOKEN_KEY'] not in {'tok-value-1', 'tok-prev-value-2'}; "
        "assert os.environ['AUTOCURE_TOKEN_KEY_PREVIOUS'] == ''; "
        "ctx.__exit__(None, None, None)"
    )
    worker = subprocess.run([sys.executable, '-I', '-B', '-c', worker_code], cwd=tmp_path,
                            env=env, capture_output=True, text=True, timeout=60)
    assert worker.returncode == 0, worker.stderr
    monkeypatch.setenv('CORS_ORIGINS', 'https://evil.example')
    assert [k for k in os.environ if k.upper() == 'CORS_ORIGINS']


def test_production_config_startup_guards(tmp_path):
    code = (
        "import sys; from pathlib import Path; "
        "sys.path.insert(0, str(Path.cwd() / 'src')); import main"
    )
    for env_extra in (
        {'CORS_ORIGINS': '*'},
        {'AUTOCURE_COOKIE_SECURE': 'yes'},
    ):
        root = tmp_path / ('guard-' + str(len(list(tmp_path.iterdir()))))
        env = _clean_env(AUTOCURE_DATA_ROOT=str(root), DB_TYPE='sqlite', AI_PROVIDER='mock',
                         AUTOCURE_PROFILE='production', AUTOCURE_TOKEN_KEY=TEST_TOKEN_KEY,
                         AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!', **env_extra)
        result = subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=60)
        assert result.returncode == 1
        assert 'AutoCure configuration error:' in result.stderr
        assert not root.exists() and not list(tmp_path.iterdir())
    root = tmp_path / 'local'
    env = _clean_env(AUTOCURE_DATA_ROOT=str(root), DB_TYPE='sqlite', AI_PROVIDER='mock',
                     AUTOCURE_PROFILE='trusted-local', CORS_ORIGINS='*')
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_production_cors_preflight_subprocess(tmp_path):
    root = tmp_path / 'app'
    probe = (
        "import json, sys; from pathlib import Path; "
        "sys.path.insert(0, str(Path.cwd() / 'src')); "
        "from fastapi.testclient import TestClient; import main; "
        "client = TestClient(main.app, base_url='https://testserver'); "
        "allowed = client.options('/api/v1/status', headers={"
        "'Origin': 'https://allowed.example', 'Access-Control-Request-Method': 'GET', "
        "'Access-Control-Request-Headers': 'X-CSRF-Token'}); "
        "denied = client.options('/api/v1/status', headers={"
        "'Origin': 'https://denied.example', 'Access-Control-Request-Method': 'GET'}); "
        "print(json.dumps({'allowed': allowed.status_code, "
        "'allowed_origin': allowed.headers.get('access-control-allow-origin'), "
        "'allowed_creds': allowed.headers.get('access-control-allow-credentials'), "
        "'denied_origin': denied.headers.get('access-control-allow-origin'), "
        "'denied_status': denied.status_code}))"
    )
    env = _clean_env(AUTOCURE_DATA_ROOT=str(root), DB_TYPE='sqlite', AI_PROVIDER='mock',
                     AUTOCURE_PROFILE='production', AUTOCURE_TOKEN_KEY=TEST_TOKEN_KEY,
                     AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!',
                     CORS_ORIGINS='https://allowed.example')
    result = subprocess.run([sys.executable, '-I', '-B', '-c', probe], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    import json
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload['allowed'] == 200
    assert payload['allowed_origin'] == 'https://allowed.example'
    assert payload['allowed_creds'] == 'true'
    assert payload['denied_origin'] is None
    # Production default has no wildcard cross-origin access.
    root2 = tmp_path / 'default'
    env2 = _clean_env(AUTOCURE_DATA_ROOT=str(root2), DB_TYPE='sqlite', AI_PROVIDER='mock',
                      AUTOCURE_PROFILE='production', AUTOCURE_TOKEN_KEY=TEST_TOKEN_KEY,
                      AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD='Strong bootstrap pass 123!')
    result2 = subprocess.run([sys.executable, '-I', '-B', '-c', probe], cwd=ROOT, env=env2,
                             capture_output=True, text=True, timeout=60)
    assert result2.returncode == 0, result2.stderr
    payload2 = json.loads(result2.stdout.strip().splitlines()[-1])
    assert payload2['allowed_origin'] is None and payload2['denied_origin'] is None


def test_production_auth_csrf_cookie_and_public_paths(offline_server, monkeypatch):
    main, _, _ = _production(offline_server, monkeypatch)
    with TestClient(main.app, base_url='https://testserver') as client:
        assert client.get('/health').status_code == 200
        page = client.get('/', follow_redirects=False)
        assert page.status_code == 302 and page.headers['location'] == '/login'
        assert 'csrf_token' in client.cookies
        api = client.get('/api/v1/status')
        assert api.status_code == 401 and api.json()['detail'] == 'Authentication required'
        lang = client.get('/languages', follow_redirects=False)
        assert lang.status_code == 401 and lang.json()['detail'] == 'Authentication required'
        docs = client.get('/docs')
        assert docs.status_code == 404 and 'csrf_token' in docs.cookies
        assert client.get('/redoc').status_code == 404
        assert client.get('/api/v1/openapi.json').status_code == 404
        signup = client.get('/signup')
        assert signup.status_code == 404 and 'csrf_token' in signup.cookies
        assert client.post('/signup', data={'username': 'x', 'password': 'y'}).status_code == 404
        webhook = client.post('/api/v1/webhook/github', json={})
        assert webhook.status_code == 503 and webhook.json()['detail'] == 'Webhook verification is not configured'
        login = client.get('/login')
        assert login.status_code == 200
        assert 'Admin: admin / admin' not in login.text and '/signup' not in login.text
        assert 'name="csrf_token"' in login.text
        csrf = client.cookies.get('csrf_token')
        assert csrf and csrf in login.text
        missing = client.post('/login', data={'username': 'admin', 'password': 'admin'},
                              follow_redirects=False)
        assert missing.status_code == 403 and 'Invalid CSRF token' in missing.text
        assert not client.cookies.get('session_token')
        wrong = client.post('/login', data={'username': 'admin', 'password': 'admin',
                                            'csrf_token': 'bad'}, follow_redirects=False)
        assert wrong.status_code == 403 and client.cookies.get('csrf_token') == csrf
        badpass = client.post('/login', data={'username': 'admin', 'password': 'wrong',
                                              'csrf_token': csrf}, follow_redirects=False)
        assert badpass.status_code == 200 and client.cookies.get('csrf_token') == csrf
        login = client.post('/login', data={'username': 'admin', 'password': 'admin',
                                            'csrf_token': csrf}, follow_redirects=False)
        assert login.status_code == 302
        cookie_header = '; '.join(login.headers.get_list('set-cookie'))
        for part in ('session_token=', 'HttpOnly', 'Secure', 'SameSite=lax',
                     'Max-Age=28800', 'Path=/'):
            assert part in cookie_header
        assert 'domain=' not in cookie_header.lower()
        assert client.get('/api/v1/users').status_code == 200
        assert client.post('/api/v1/users', json={'username': 'x', 'password': 'Strong pass 123!'}).status_code == 403
        assert client.post('/api/v1/users', headers={'X-CSRF-Token': 'wrong'},
                           json={'username': 'x', 'password': 'Strong pass 123!'}).status_code == 403
        csrf = client.cookies.get('csrf_token')
        logout = client.post('/logout', data={'csrf_token': csrf},
                             follow_redirects=False)
        assert logout.status_code == 302
        logout_cookie = '; '.join(logout.headers.get_list('set-cookie')).lower()
        assert 'session_token=' in logout_cookie and 'max-age=0' in logout_cookie
        assert 'secure' in logout_cookie and 'httponly' in logout_cookie
        assert client.get('/api/v1/users').status_code == 401


def test_production_trusted_local_login_template_and_visualizer(offline_server, monkeypatch):
    main, _, _ = _production(offline_server, monkeypatch)
    with TestClient(main.app, base_url='https://testserver') as client:
        csrf, _ = _login(client, 'admin', 'admin')
        page = client.get('/visualizer')
        assert page.status_code == 200
        text = page.text
        wrapper_at = text.index('X-CSRF-Token')
        module_at = text.index('<script type="module"')
        assert wrapper_at < module_at
        assert 'location.origin' in text and 'Headers' in text
        payload = '</script><script>alert(1)</script>'
        bad = client.get('/visualizer', params={'repo': payload})
        assert bad.status_code == 400 and payload not in bad.text
        reports = client.get('/reports')
        logs = client.get('/logs')
        assert reports.status_code == 200 and 'var PRODUCTION_UI = true' in reports.text
        assert logs.status_code == 200 and 'All visible services' in logs.text
        assert 'visibleData.services' in logs.text and 'visibleData.connections' not in logs.text
    monkeypatch.setattr(main, 'PROFILE', 'trusted-local')
    monkeypatch.setattr(main, 'COOKIE_SECURE', False)
    with TestClient(main.app) as client:
        login = client.get('/login')
        assert 'Admin: admin / admin' not in login.text
        assert 'href="/signup"' in login.text
        assert client.post('/login', data={'username': 'admin', 'password': 'admin'},
                           follow_redirects=False).status_code == 302
        visualizer = client.get('/visualizer')
        assert visualizer.status_code == 200 and 'function _csrfCookie' not in visualizer.text


def test_production_viewer_provisioning_and_ownership_matrix(offline_server, monkeypatch, tmp_path):
    main, _, _ = _production(offline_server, monkeypatch)
    store = main.get_report_store()
    username = 'h2b-alice'
    password = 'Viewer pass 123!'
    admin_uid = 'admin-owner-svc'
    viewer_uid = username
    legacy_uid = 'legacy-empty-owner'
    report_ids = []
    maintenance = False
    try:
        with TestClient(main.app, base_url='https://testserver') as client:
            csrf, _ = _login(client, 'admin', 'admin')
            headers = {'X-CSRF-Token': csrf}
            created = client.post('/api/v1/users', headers=headers,
                                  json={'username': username, 'password': password})
            assert created.status_code == 201, created.text
            assert created.json()['role'] == 'viewer' and 'password' not in created.json()
            assert client.post('/api/v1/users', headers=headers,
                               json={'username': username, 'password': password}).status_code == 409
            assert client.post('/api/v1/users', headers=headers,
                               json={'username': 'admin', 'password': 'Strong pass 123!'}).status_code == 400
            for body in ({'username': ['bad'], 'password': 'Strong pass 123!'},
                         {'username': 'valid-name', 'password': 123456789012},
                         ['not', 'a', 'dict']):
                assert client.post('/api/v1/users', headers=headers, json=body).status_code == 400
            for uid, repo_url in [(admin_uid, 'https://github.com/test/repo'),
                                  (viewer_uid, 'https://github.com/test/repo')]:
                resp = client.post('/api/v1/register', headers=headers, json={
                    'user_id': uid, 'repo_url': repo_url, 'repo_token': '',
                    'base_branch': 'main',
                })
                assert resp.status_code == 200, resp.text
            main.user_registrations[legacy_uid] = UserRegistration(
                user_id=legacy_uid, repo_url='https://github.com/test/legacy',
                repo_token='', base_branch='main',
            )
            main._registration_owners[legacy_uid] = ''
            assert main._registration_owners[admin_uid] == 'admin'
            for uid, sev, err, conf, proposals in [
                (admin_uid, 'high', 'IndexError', 0.5, 1),
                (viewer_uid, 'medium', 'ValueError', 0.75, 2),
                (viewer_uid, 'low', 'KeyError', 1.5, 0),
            ]:
                rid = store.insert(file_path=str(tmp_path / (uid + '.html')),
                                   file_name=uid + '.html', user_id=uid,
                                   error_type=err, severity=sev, confidence=conf,
                                   report_type='analysis' if uid == viewer_uid else 'review',
                                   proposals_count=proposals)
                report_ids.append(rid)
            db_path = store.db_path
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute("UPDATE reports SET created_at='2026-01-01T00:00:00+00:00' WHERE report_id=?",
                             (report_ids[0],))
                conn.execute("UPDATE reports SET created_at='2026-01-02T00:00:00+00:00' WHERE report_id=?",
                             (report_ids[1],))
                conn.execute("UPDATE reports SET created_at='2026-01-03T00:00:00+00:00' WHERE report_id=?",
                             (report_ids[2],))
                conn.commit()
            main.manager.log_buffers[admin_uid] = [LogEntry(level='ERROR', message='admin secret')]
            main.manager.log_buffers[viewer_uid] = [LogEntry(level='INFO', message='viewer log')]
            main.manager.log_buffers[legacy_uid] = [LogEntry(level='INFO', message='legacy log')]
            main.user_repos[admin_uid] = SimpleNamespace(
                local_path=tmp_path / 'admin', current_branch='main', latest_commit='a')
            main.user_repos[viewer_uid] = SimpleNamespace(
                local_path=tmp_path / 'viewer', current_branch='main', latest_commit='b')
            admin_stats = client.get('/api/v1/reports/stats')
            assert admin_stats.status_code == 200
            admin_total = admin_stats.json()['total']

            _login(client, username, password)
            viewer_csrf = client.cookies.get('csrf_token')
            vh = {'X-CSRF-Token': viewer_csrf}
            users = client.get('/api/v1/users').json()['users']
            assert [u['username'] for u in users] == [username]
            for method, path, body in [
                ('post', '/api/v1/users', {'username': 'x', 'password': 'Strong pass 123!'}),
                ('post', '/api/v1/register', {'user_id': 'x', 'repo_url': 'https://github.com/a/b'}),
                ('delete', f'/api/v1/users/{username}', None),
                ('post', '/api/v1/repo/x/sync', None),
                ('post', '/api/v1/repo/x/apply-fix', {'fixes': []}),
                ('post', '/api/v1/review/x/branch', {'branch': 'x'}),
                ('delete', '/api/v1/reports/' + report_ids[0], None),
                ('delete', f'/api/v1/logs/{admin_uid}', None),
            ]:
                response = getattr(client, method)(path, headers=vh, json=body) if body is not None \
                    else getattr(client, method)(path, headers=vh)
                assert response.status_code == 403, (method, path, response.status_code, response.text)
                assert response.json()['detail'] == 'Admin role required'
            assert client.get('/api/v1/logs/server').status_code == 403
            for path in (f'/api/v1/user/{admin_uid}', f'/api/v1/repo/{admin_uid}/status',
                         f'/api/v1/logs/{admin_uid}', f'/api/v1/user/{legacy_uid}'):
                assert client.get(path).status_code == 404, path
            registered = client.get('/api/v1/repos/registered').json()['repos']
            ids = {item['user_id'] for item in registered}
            assert ids == {viewer_uid}
            logs = client.get('/api/v1/logs').json()['logs']
            assert {item['user_id'] for item in logs} == {viewer_uid}
            status = client.get('/api/v1/status').json()
            assert status['registered_users'] == 1 and status['repositories_synced'] == 1
            summary = client.get('/api/v1/dashboard/summary').json()
            assert summary['registered_services'] == 1 and summary['total_reports'] == 2
            assert summary['total_logs'] == 1
            report_list = client.get('/api/v1/reports').json()
            assert report_list['total'] == 2
            assert [r['report_id'] for r in report_list['reports']] == [report_ids[2], report_ids[1]]
            only = client.get('/api/v1/reports', params={'user_id': viewer_uid}).json()
            assert only['total'] == 2
            assert client.get('/api/v1/reports', params={'user_id': admin_uid}).status_code == 404
            stats = client.get('/api/v1/reports/stats')
            assert stats.status_code == 200
            payload = stats.json()
            assert payload == {
                'total': 2, 'total_reports': 2,
                'by_type': {'analysis': 2}, 'by_severity': {'medium': 1, 'low': 1},
                'avg_confidence': 45.0, 'unique_error_types': 2,
                'total_proposals': 2, 'latest_report_at': '2026-01-03T00:00:00+00:00',
            }
            assert admin_total >= 3
            for suffix in ('', '/proposals', '/view'):
                assert client.get(f'/api/v1/reports/{report_ids[0]}{suffix}').status_code == 404
            assert client.get(f'/api/v1/user/{viewer_uid}').status_code == 200
            assert client.get('/api/v1/languages').status_code == 200
            assert client.post('/api/v1/parse/code', headers=vh,
                               json={'code': 'x = 1', 'language': 'python'}).status_code == 200
            assert client.post('/api/v1/parse/file', headers=vh,
                               json={'user_id': admin_uid, 'file_path': 'processor.py'}).status_code == 404
            assert client.post('/api/v1/parse/file', headers=vh,
                               json={'user_id': ['bad'], 'file_path': 'processor.py'}).status_code == 400
            null_user = client.post('/api/v1/parse/file', headers=vh,
                                    json={'user_id': None, 'file_path': 'processor.py'})
            assert null_user.status_code == 400 and null_user.json()['detail'] == 'Invalid user_id'
            assert client.post('/api/v1/visualize/repo', headers=vh,
                               json={'user_id': admin_uid}).status_code == 404
            old_viewer_token = client.cookies.get('session_token')
            _login(client, 'admin', 'admin')
            admin_csrf = client.cookies.get('csrf_token')
            assert client.get('/api/v1/users').json()['users']
            assert client.delete('/api/v1/users/admin',
                                 headers={'X-CSRF-Token': admin_csrf}).status_code == 400
            assert client.delete(f'/api/v1/users/{username}',
                                 headers={'X-CSRF-Token': admin_csrf}).status_code == 200
            assert main._auth.get_session(old_viewer_token) is None
            client.cookies.clear()
            client.cookies.set('session_token', old_viewer_token, domain='testserver', path='/')
            assert client.get('/api/v1/users').status_code == 401
            maintenance = True
    finally:
        if not maintenance:
            user = main._auth.get_user_by_username(username)
            if user:
                main._auth.delete_user(user.id)
        for rid in report_ids:
            store.delete(rid)
        for uid in (admin_uid, viewer_uid, legacy_uid):
            main.user_registrations.pop(uid, None)
            main._registration_owners.pop(uid, None)
            main.user_repos.pop(uid, None)
            main.manager.log_buffers.pop(uid, None)
            main.manager._has_errors.pop(uid, None)


def test_production_dashboard_ws_authorization_and_logout(offline_server, monkeypatch):
    main, _, _ = _production(offline_server, monkeypatch)
    username = 'h2b-ws-viewer'
    password = 'Viewer pass 123!'
    with TestClient(main.app, base_url='https://testserver') as client:
        csrf, _ = _login(client, 'admin', 'admin')
        headers = {'X-CSRF-Token': csrf}
        try:
            token = client.cookies.get('session_token')
            assert token
            ws_headers = {'Origin': 'https://testserver', 'Cookie': f'session_token={token}'}
            with client.websocket_connect('/ws/dashboard', headers=ws_headers) as ws:
                assert len(main.manager.dashboard_sockets) == 1
                client.portal.call(main.manager.broadcast_dashboard, {'type': 'probe'})
                assert ws.receive_json() == {'type': 'probe'}
                logout_csrf = client.cookies.get('csrf_token')
                client.post('/logout', data={'csrf_token': logout_csrf},
                            follow_redirects=False)
                assert main.manager.dashboard_sockets == []
            # Re-login admin, create viewer, verify viewer/cross-origin/missing-cookie rejection.
            csrf, _ = _login(client, 'admin', 'admin')
            headers = {'X-CSRF-Token': csrf}
            assert client.post('/api/v1/users', headers=headers,
                               json={'username': username, 'password': password}).status_code == 201
            admin_token = client.cookies.get('session_token')
            for origin in ('https://evil.example', 'null'):
                with pytest.raises(Exception):
                    with client.websocket_connect('/ws/dashboard', headers={
                        'Origin': origin, 'Cookie': f'session_token={admin_token}'}):
                        pass
            _login(client, username, password)
            viewer_token = client.cookies.get('session_token')
            with pytest.raises(Exception):
                with client.websocket_connect('/ws/dashboard', headers={
                    'Origin': 'https://testserver', 'Cookie': f'session_token={viewer_token}'}):
                    pass
            assert main.manager.dashboard_sockets == []
            client.cookies.clear()
            with pytest.raises(Exception):
                with client.websocket_connect('/ws/dashboard', headers={'Origin': 'https://testserver'}):
                    pass
        finally:
            user = main._auth.get_user_by_username(username)
            if user:
                main._auth.delete_user(user.id)
            main.manager.dashboard_sockets.clear()
            main.manager.dashboard_users.clear()
            main.manager.dashboard_tokens.clear()
