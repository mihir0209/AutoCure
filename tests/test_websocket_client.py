"""Public Python client and standard logging adapter against real WebSocket peers."""

import asyncio
import json
import logging
from pathlib import Path
import threading

import websockets

from src.websocket_client.autocure_handler import AutoCureHandler, attach_autocure
from src.websocket_client.python_client import SelfHealerClient, _connect_kwargs


async def until(condition):
    async def check():
        while not condition():
            await asyncio.sleep(0.02)
    await asyncio.wait_for(check(), 10)


async def test_client_preconnect_queue_delivery_and_restart(client, live_server):
    uid = 'python-client'
    assert (await client.post('/api/v1/register', json={'user_id': uid, 'repo_url': 'https://github.com/test/repo'})).is_success
    stream = SelfHealerClient(live_server.replace('http:', 'ws:') + '/ws/logs/' + uid, 'worker', capacity=2)
    stream.info('evicted')
    stream.info('first')
    stream.error('IndexError: list index out of range', payload={'id': 123}, source_file='processor.py',
                 line_number=2, api_endpoint='/pick', http_method='POST', response_status=500)
    assert stream.dropped == 1
    for run in range(2):
        stream.connect()
        stream.connect()
        try:
            await until(lambda: stream.is_connected)
            if run == 0:
                await until(lambda: stream.last_result)
                assert stream.last_result['payload']['fix_proposals_count'] == 1
                items = (await client.get(f'/api/v1/logs/{uid}')).json()['logs']
                assert [item['level'] for item in items] == ['INFO', 'ERROR']
                assert items[-1]['response_status'] == 500 and items[-1]['payload'] == {'id': 123}
        finally:
            await asyncio.to_thread(stream.disconnect)
        assert not stream.is_connected
    stream.connect()
    await asyncio.to_thread(stream.disconnect)
    assert not any(t.name == 'autocure-client' for t in threading.enumerate())


async def test_sync_logging_from_worker_preserves_exception_and_detaches(monkeypatch):
    received = []

    async def sink(ws):
        async for raw in ws:
            received.append(json.loads(raw))

    def report_failure():
        logger.info('ignore me')
        try:
            [][0]
        except IndexError:
            logger.exception('lookup failed', extra={'response_status': 500})

    async with websockets.serve(sink, '127.0.0.1', 0) as server:
        monkeypatch.setenv('AUTOCURE_WS_URL', f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/ws/logs/job')
        monkeypatch.setenv('AUTOCURE_SERVICE', 'job')
        logger = logging.getLogger('autocure.worker')
        original = logger.handlers[:]
        handler = await asyncio.to_thread(attach_autocure, logger_name=logger.name, source_root=Path(__file__).parent)
        try:
            assert attach_autocure(logger_name=logger.name) is handler
            await asyncio.to_thread(report_failure)
            await until(lambda: received)
            entry, = received
            assert entry['source'] == 'job' and entry['source_file'] == Path(__file__).name
            assert entry['response_status'] == 500 and 'IndexError:' in entry['stack_trace']
            assert f'File "{entry["source_file"]}", line {entry["line_number"]}' in entry['stack_trace']
        finally:
            await asyncio.to_thread(handler.close)
        assert logger.handlers == original and not handler.is_connected


async def test_disabled_reconnect_exits_after_first_close():
    connections = []

    async def sink(ws):
        connections.append(ws)
        await ws.close()

    async with websockets.serve(sink, '127.0.0.1', 0) as server:
        stream = SelfHealerClient(f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}', auto_reconnect=False)
        stream.connect()
        try:
            await until(lambda: connections and not stream._thread.is_alive())
            assert len(connections) == 1 and not stream.is_connected
        finally:
            await asyncio.to_thread(stream.disconnect)


def test_connect_kwargs_selects_websockets_header_keyword():
    def modern(uri, *, additional_headers=None):
        pass

    def legacy(uri, *, extra_headers=None):
        pass

    token = 'acs_header_test_token'
    assert _connect_kwargs(modern, token) == {
        'additional_headers': {'Authorization': f'Bearer {token}'}}
    assert _connect_kwargs(legacy, token) == {
        'extra_headers': {'Authorization': f'Bearer {token}'}}
    assert _connect_kwargs(modern, None) == {}
    assert _connect_kwargs(legacy, '') == {}


def _request_authorization(ws):
    request = getattr(ws, 'request', None)
    headers = getattr(request, 'headers', None)
    if headers is None:
        headers = getattr(ws, 'request_headers', {})
    return headers.get('Authorization')


async def test_client_and_attach_send_bearer_without_logging_token(monkeypatch, caplog):
    received = []
    token = 'acs_client_secret_marker'

    async def sink(ws):
        received.append(_request_authorization(ws))
        await ws.close()

    caplog.set_level(logging.DEBUG)
    async with websockets.serve(sink, '127.0.0.1', 0) as server:
        url = f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/ws/logs/tok'
        client = SelfHealerClient(url, token=token, auto_reconnect=False)
        client.connect()
        try:
            await until(lambda: received)
            assert received[-1] == f'Bearer {token}'
        finally:
            await asyncio.to_thread(client.disconnect)
        client_records = [record.getMessage() for record in caplog.records
                          if record.name == 'autocure.websocket_client']
        assert all(token not in message for message in client_records)
        assert token not in str(client.last_error)

        received.clear()
        plain = SelfHealerClient(url, auto_reconnect=False)
        plain.connect()
        try:
            await until(lambda: received)
            assert received[-1] is None
        finally:
            await asyncio.to_thread(plain.disconnect)

        received.clear()
        logger = logging.getLogger('autocure.h10.token')
        original = logger.handlers[:]
        monkeypatch.setenv('AUTOCURE_WS_URL', url)
        monkeypatch.setenv('AUTOCURE_SERVICE', 'tok')
        monkeypatch.setenv('AUTOCURE_SERVICE_TOKEN', token)
        handler = attach_autocure(logger_name=logger.name, source_root=Path(__file__).parent)
        try:
            await until(lambda: received)
            assert received[-1] == f'Bearer {token}'
        finally:
            await asyncio.to_thread(handler.close)
        assert logger.handlers == original
        assert AutoCureHandler(url, token=token).stream.token == token


async def test_client_redacts_invalid_multiline_token_error(caplog):
    token = 'acs_bad\nsecret-tail-marker'
    caplog.set_level(logging.DEBUG)
    stream = SelfHealerClient('ws://127.0.0.1:9/ws/logs/bad', token=token,
                              auto_reconnect=False)
    stream.connect()
    try:
        await until(lambda: not stream._thread.is_alive())
    finally:
        await asyncio.to_thread(stream.disconnect)
    assert stream.last_error
    assert 'acs_bad' not in stream.last_error
    assert 'secret-tail-marker' not in stream.last_error
    assert token not in caplog.text
    assert 'secret-tail-marker' not in caplog.text
