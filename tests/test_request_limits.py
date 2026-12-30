"""H4 request limits, webhook policy, log/WS bounds and fail-closed rate tests."""

import asyncio
import io
import json
import os
import zipfile
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from fastapi.responses import JSONResponse

from config import load_config
from request_limits import (
    BodyLimitMiddleware, LocalRateLimiter, RequestLimitError, ZipLimits,
    parse_limit, reset_local_rate_limiter, truncate_text,
    validate_webhook_signature, validate_zip_entries,
)
from utils import cache
from utils.models import LogEntry


ROOT = __import__('pathlib').Path(__file__).resolve().parents[1]
H4_KEYS = {
    'AUTOCURE_MAX_REQUEST_BYTES', 'AUTOCURE_MAX_UPLOAD_BYTES',
    'AUTOCURE_MAX_ZIP_ENTRIES', 'AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES',
    'AUTOCURE_MAX_ZIP_FILE_BYTES', 'AUTOCURE_MAX_WS_MESSAGE_BYTES',
    'AUTOCURE_MAX_LOG_MESSAGE_BYTES', 'AUTOCURE_WORKERS',
}


def _clean_env(**values):
    env = {key: value for key, value in os.environ.items() if key.upper() not in H4_KEYS}
    env.update(PYTHON_DOTENV_DISABLED='1', PYTHONDONTWRITEBYTECODE='1', **values)
    return env


def _zip_bytes(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buffer.getvalue()


def test_parse_limit_config_and_scrub(tmp_path, monkeypatch):
    assert parse_limit(None, 'X', 5, minimum=1, maximum=10) == 5
    assert parse_limit(' 7 ', 'X', 5, minimum=1, maximum=10) == 7
    for bad in ('0', '11', '-1', '+2', '1.5', '1 2', 'abc'):
        with pytest.raises(ValueError, match='X must be between 1 and 10'):
            parse_limit(bad, 'X', 5, minimum=1, maximum=10)
    monkeypatch.setenv('AUTOCURE_DATA_ROOT', str(tmp_path))
    monkeypatch.setenv('AUTOCURE_PROFILE', 'trusted-local')
    for key in H4_KEYS:
        monkeypatch.delenv(key, raising=False)
    defaults = load_config()
    assert defaults.max_request_bytes == 2 * 1024 * 1024
    assert defaults.max_ws_message_bytes == 262144 and defaults.max_code_bytes == 512 * 1024
    monkeypatch.setenv('AUTOCURE_MAX_REQUEST_BYTES', '4096')
    monkeypatch.setenv('AUTOCURE_MAX_ZIP_ENTRIES', '12')
    changed = load_config()
    assert changed.max_request_bytes == 4096 and changed.max_zip_entries == 12
    monkeypatch.setenv('AUTOCURE_MAX_LOG_MESSAGE_BYTES', '64')
    with pytest.raises(ValueError, match='AUTOCURE_MAX_LOG_MESSAGE_BYTES'):
        load_config()
    from scripts.verify import _child_environment
    monkeypatch.setenv('AUTOCURE_MAX_ZIP_ENTRIES', '1')
    monkeypatch.setenv('aUtOcUrE_WoRkErS', '8')
    child = _child_environment(tmp_path)
    assert not {k.upper() for k in _clean_env()} & H4_KEYS
    assert not {k.upper() for k in child} & H4_KEYS


def test_body_limit_middleware_chunked_and_response_replacement():
    app = FastAPI()
    app.add_middleware(BodyLimitMiddleware, max_request_bytes=20, max_upload_bytes=100,
                       upload_paths=('/upload/zip',))

    @app.post('/api/echo')
    async def echo(request: Request):
        return {'len': len(await request.body())}

    @app.post('/api/catch')
    async def catch(request: Request):
        try:
            await request.body()
        except Exception:
            return JSONResponse({'detail': 'caught'}, status_code=400)
        return {'ok': True}

    @app.post('/upload/zip')
    async def upload(request: Request):
        return {'len': len(await request.body())}

    with TestClient(app) as client:
        assert client.post('/api/echo', content=b'x' * 20).status_code == 200
        fast = client.post('/api/echo', content=b'x' * 21)
        assert fast.status_code == 413 and fast.json() == {'detail': 'Request body too large'}
        replaced = client.post('/api/catch', content=b'x' * 21)
        assert replaced.status_code == 413 and replaced.json()['detail'] == 'Request body too large'
        # No content-length (chunked/generator) is counted and still returns 413.
        def chunks():
            yield b'a' * 15
            yield b'b' * 10
        chunked = client.post('/api/catch', content=chunks())
        assert chunked.status_code == 413 and chunked.json()['detail'] == 'Request body too large'
        assert client.post('/upload/zip', content=b'z' * 90).status_code == 200
        assert client.post('/upload/zip', content=b'z' * 101).status_code == 413


def test_zip_validation_and_limits(tmp_path):
    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes([('pkg/', b''), ('pkg/a.py', b'x = 1\n')])))
    files = validate_zip_entries(zf, ZipLimits())
    assert [f.filename for f in files] == ['pkg/a.py']
    bad_archives = [
        [('../evil.py', b'x')], [('C:/evil.py', b'x')], [('/abs.py', b'x')],
        [('a//b.py', b'x')], [('./a.py', b'x')],
        [('A.py', b'x'), ('a.py', b'y')],
    ]
    for entries in bad_archives:
        zf = zipfile.ZipFile(io.BytesIO(_zip_bytes(entries)))
        with pytest.raises(RequestLimitError):
            validate_zip_entries(zf, ZipLimits())
    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes([('a/b.py', b'x')])))
    zf.infolist()[0].orig_filename = 'a\\b.py'
    with pytest.raises(RequestLimitError):
        validate_zip_entries(zf, ZipLimits())
    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes([('a.py', b'x')])))
    zf.infolist()[0].flag_bits |= 0x1
    with pytest.raises(RequestLimitError):
        validate_zip_entries(zf, ZipLimits())
    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes([('link.py', b'target')])))
    zf.infolist()[0].external_attr = (0o120777 << 16)
    with pytest.raises(RequestLimitError):
        validate_zip_entries(zf, ZipLimits())
    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes([('a.py', b'x' * 2000)])))
    with pytest.raises(RequestLimitError):
        validate_zip_entries(zf, ZipLimits(max_file_bytes=1024))
    with pytest.raises(RequestLimitError):
        validate_zip_entries(zf, ZipLimits(max_uncompressed_bytes=1024))
    zf = zipfile.ZipFile(io.BytesIO(_zip_bytes([('a.py', b'0' * 5000)])))
    with pytest.raises(RequestLimitError):
        validate_zip_entries(zf, ZipLimits(max_file_bytes=10000, max_uncompressed_bytes=10000, max_ratio=2))
    assert truncate_text('ééé', 3) == 'é'
    assert truncate_text(None, 4) == '' and truncate_text(123, 2) == '12'
    with pytest.raises(ValueError):
        truncate_text('x', -1)


def test_endpoint_bounds_and_log_ws(offline_server, monkeypatch, tmp_path):
    main, _, _ = offline_server
    with TestClient(main.app) as client:
        zip_data = _zip_bytes([('pkg/a.py', b'x = 1\n')])
        good = client.post('/upload/zip', files={'file': ('project.zip', zip_data, 'application/zip')})
        assert good.status_code == 200, good.text
        monkeypatch.setattr(main.config, 'max_zip_entries', 1)
        two = _zip_bytes([('a.py', b'x=1\n'), ('b.py', b'y=2\n')])
        rejected = client.post('/upload/zip', files={'file': ('p.zip', two, 'application/zip')})
        assert rejected.status_code == 400
        monkeypatch.setattr(main.config, 'max_zip_entries', 1000)
        too_large_code = 'x = 1\n' + '#' * (512 * 1024 + 10)
        large = client.post('/parse/code', json={'code': too_large_code, 'filename': 'a.py'})
        assert large.status_code == 400 and large.json()['detail'] == 'Code snippet too large'
        bad_surrogate = client.post('/parse/code',
                                     content=b'{"code":"\\ud800","filename":"a.py"}',
                                     headers={'Content-Type': 'application/json'})
        assert bad_surrogate.status_code == 400 and bad_surrogate.json()['detail'] == 'Invalid code'
        alias = client.post('/parse/code', json={'content': 'x = 1', 'language': 'python'})
        assert alias.status_code == 200
        bad_name = client.post('/parse/code', json={'code': 'x = 1', 'filename': 'x' * 256})
        assert bad_name.status_code == 400
        assert client.post('/api/v1/parse/file', json={'user_id': 'none', 'file_path': 'x' * 1025}).status_code == 400
        assert client.post('/api/v1/parse/code', json={'code': 123}).status_code == 400
        assert client.post('/api/v1/parse/code', content=b'{"code":"\\ud800"}',
                           headers={'Content-Type': 'application/json'}).status_code == 400
        # Log entry bounding (bytes, payload/metadata, numeric, minimal fallback).
        monkeypatch.setattr(main.config, 'max_log_message_bytes', 128)
        monkeypatch.setattr(main.config, 'max_ws_message_bytes', 1024)
        entry = LogEntry(level='ERROR', user_id='x' * 300, message='é' * 500,
                         source='s' * 300, stack_trace='t' * 300, raw_line='r' * 300,
                         payload={'big': 'p' * 5000}, metadata={'k': 'm' * 5000},
                         line_number=10 ** 100, response_status=999999)
        main.manager.add_log('user', entry)
        stored = main.manager.log_buffers['user'][-1]
        raw = json.dumps(stored.model_dump(mode='json'), ensure_ascii=False).encode('utf-8')
        assert len(raw) <= 1024 and len(stored.message.encode('utf-8')) <= 128
        assert stored.payload == {'truncated': True} and stored.metadata == {'truncated': True}
        assert stored.user_id.encode('utf-8').__len__() <= 128
        main.manager.log_buffers.pop('user', None)
        # Outgoing dashboard frame bound.
        sent = []
        class FakeWs:
            async def send_json(self, data): sent.append(data)
        main.manager.dashboard_sockets.append(FakeWs())
        try:
            asyncio.run(main.manager.broadcast_dashboard({'type': 'x', 'blob': 'z' * 5000}))
        finally:
            main.manager.dashboard_sockets.clear()
        assert sent and sent[0]['type'] == 'event_truncated'
        # Oversized WS log frame closes 1009.
        with pytest.raises(Exception):
            with client.websocket_connect('/ws/logs/ws-bound') as ws:
                ws.send_text(json.dumps({'level': 'INFO', 'message': 'x' * 3000}))
                ws.receive_json()
        # Server log endpoint limits/tail.
        log_path = tmp_path / 'app.log'
        lines = ''.join(f'2026-01-01 00:00:00 | server | INFO | line-{i}-' + 'z' * 80 + '\n'
                        for i in range(120))
        log_path.write_text(lines, encoding='utf-8')
        monkeypatch.setattr(main, '_APP_LOG_PATH', log_path)
        assert client.get('/api/v1/logs/server', params={'limit': 0}).status_code == 422
        assert client.get('/api/v1/logs/server', params={'limit': 1001}).status_code == 422
        small = client.get('/api/v1/logs/server', params={'limit': 5})
        assert small.status_code == 200 and len(small.json()['logs']) <= 5


def test_rate_limiter_fail_closed_and_endpoints(offline_server, monkeypatch):
    limiter = LocalRateLimiter(max_keys=2)
    now = {'t': 100.0}
    monkeypatch.setattr('request_limits.time.monotonic', lambda: now['t'])
    assert limiter.check('a', 'x', 2, 10) == (True, 1)
    assert limiter.check('a', 'x', 2, 10) == (True, 2)
    assert limiter.check('a', 'x', 2, 10) == (False, 2)
    now['t'] = 111.0
    assert limiter.check('a', 'x', 2, 10) == (True, 1)
    assert limiter.check('a', 'x', 0, 10) == (False, 0)
    assert limiter.check('b', 'x', 1, 10) == (True, 1)
    assert limiter.check('c', 'x', 1, 10) == (True, 1)
    limiter.reset()
    assert limiter.check('a', 'x', 1, 10) == (True, 1)
    mixed = LocalRateLimiter()
    now['t'] = 0.0
    assert mixed.check('a', 'w', 1, 60) == (True, 1)
    now['t'] = 2.0
    assert mixed.check('b', 'w', 1, 1) == (True, 1)
    now['t'] = 5.0
    assert mixed.check('a', 'w', 1, 60) == (False, 1)

    async def fake_failure(*args, **kwargs):
        raise RuntimeError('redis down')
    monkeypatch.setattr(cache, '_available', lambda: True)
    monkeypatch.setattr(cache, '_redis', lambda: SimpleNamespace(check_rate_limit=fake_failure))
    reset_local_rate_limiter()
    assert asyncio.run(cache.check_rate('local', 'probe', 2, 60)) == (True, 1)
    assert asyncio.run(cache.check_rate('local', 'probe', 2, 60)) == (True, 2)
    assert asyncio.run(cache.check_rate('local', 'probe', 2, 60)) == (False, 2)
    class BrokenLimiter:
        def check(self, *args):
            raise RuntimeError('broken')
    monkeypatch.setattr('request_limits.local_rate_limiter', lambda: BrokenLimiter())
    assert asyncio.run(cache.check_rate('x', 'probe', 2, 60)) == (False, 0)
    monkeypatch.undo()

    main, _, _ = offline_server
    reset_local_rate_limiter()
    monkeypatch.setattr(main.config.rate_limits, 'login_attempts_per_minute', 1)
    with TestClient(main.app) as client:
        first = client.post('/login', data={'username': 'nope', 'password': 'wrong'})
        assert first.status_code == 200
        second = client.post('/login', data={'username': 'nope', 'password': 'wrong'})
        assert second.status_code == 429 and second.json()['detail'] == 'Rate limit exceeded'
        assert second.headers['retry-after'] == '60'
    reset_local_rate_limiter()
    monkeypatch.setattr(main.config.rate_limits, 'login_attempts_per_minute', 20)
    monkeypatch.setattr(main.config.rate_limits, 'uploads_per_minute', 1)
    with TestClient(main.app) as client:
        first = client.post('/upload/file', files={'file': ('a.py', b'x = 1\n', 'text/plain')})
        assert first.status_code != 429
        second = client.post('/upload/file', files={'file': ('a.py', b'x = 1\n', 'text/plain')})
        assert second.status_code == 429 and second.headers['retry-after'] == '60'


def test_webhook_production_policy_and_signature(offline_server, monkeypatch):
    import hashlib
    import hmac
    from access_control import generate_csrf_token
    main, _, _ = offline_server
    secret = 'webhook-test-secret'
    def sign(body: bytes) -> str:
        return 'sha256=' + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert validate_webhook_signature(secret, b'{}', sign(b'{}'))
    assert validate_webhook_signature(secret, b'{}', sign(b'{}').upper().replace('SHA256=', 'sha256='))
    for bad in ('', 'sha256=', 'sha256=' + '0' * 64, 'md5=' + '0' * 32):
        assert not validate_webhook_signature(secret, b'{}', bad)
    assert not validate_webhook_signature('', b'{}', sign(b'{}'))
    assert not validate_webhook_signature('\ud800', b'{}', 'sha256=' + '0' * 64)
    monkeypatch.setattr(main, 'PROFILE', 'production')
    monkeypatch.setattr(main, 'COOKIE_SECURE', True)
    monkeypatch.setattr(main.config.github, 'pr_webhook_secret', None)
    with TestClient(main.app, base_url='https://testserver') as client:
        assert client.post('/api/v1/webhook/github', json={}).status_code == 503
    monkeypatch.setattr(main.config.github, 'pr_webhook_secret', secret)
    monkeypatch.setattr(main.config.rate_limits, 'webhook_requests_per_minute', 5)
    reset_local_rate_limiter()
    with TestClient(main.app, base_url='https://testserver') as client:
        body = json.dumps({'action': 'opened', 'repository': {'full_name': 'test/repo'}}).encode()
        assert client.post('/api/v1/webhook/github', content=body,
                           headers={'X-GitHub-Event': 'push'}).status_code == 401
        bad = client.post('/api/v1/webhook/github', content=body,
                          headers={'X-Hub-Signature-256': 'sha256=' + '0' * 64,
                                   'X-GitHub-Event': 'push'})
        assert bad.status_code == 401
        ping = client.post('/api/v1/webhook/github', content=b'{}',
                           headers={'X-Hub-Signature-256': sign(b'{}'), 'X-GitHub-Event': 'ping'})
        assert ping.status_code == 200 and ping.json() == {'status': 'received'}
        unsupported = client.post('/api/v1/webhook/github', content=body,
                                  headers={'X-Hub-Signature-256': sign(body),
                                           'X-GitHub-Event': 'issues'})
        assert unsupported.status_code == 400
        monkeypatch.setattr(main.config.rate_limits, 'webhook_requests_per_minute', 1)
        reset_local_rate_limiter()
        one = client.post('/api/v1/webhook/github', content=b'{}',
                          headers={'X-Hub-Signature-256': sign(b'{}'), 'X-GitHub-Event': 'ping'})
        assert one.status_code == 200
        limited = client.post('/api/v1/webhook/github', content=b'{}',
                              headers={'X-Hub-Signature-256': sign(b'{}'), 'X-GitHub-Event': 'ping'})
        assert limited.status_code == 429 and limited.headers['retry-after'] == '60'
