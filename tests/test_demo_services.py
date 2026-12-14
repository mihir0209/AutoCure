"""HTTP behavior and real WebSocket delivery from the four demo services."""

import asyncio
from contextlib import ExitStack
from copy import deepcopy
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import logging
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
import websockets

from conftest import serve_app
from demo_services import analytics_service as analytics, inventory_service as inventory
from demo_services import notification_service as notification, payment_service as payment
from demo_services.autocure_client import AutoCureHandler


@pytest.fixture(autouse=True)
def demo_environment(monkeypatch):
    monkeypatch.setenv('AUTOCURE_ENABLED', '0')
    monkeypatch.delenv('AUTOCURE_WS', raising=False)
    monkeypatch.delenv('AUTOCURE_INJECT_ERRORS', raising=False)


def test_stock_orders_and_discount_boundaries(monkeypatch):
    monkeypatch.setattr(inventory, 'products', deepcopy(inventory.products))
    monkeypatch.setattr(inventory, 'order_counter', 0)
    with TestClient(inventory.app) as http:
        assert http.get('/api/warehouse/primary').status_code == 404
        sku = 'SKU001'
        product = f'/api/products/{sku}'
        initial = http.get(product).json()
        for route in ('/api/orders', '/api/restock'):
            for qty in (0, -1, True, 0.5, None, '3', 10**100):
                assert http.post(route, json={'sku': sku, 'quantity': qty}).status_code == 400
            assert http.post(route, json={'sku': [], 'quantity': 2}).status_code == 400
            assert http.post(route, json={'sku': 'unknown', 'quantity': 2}).status_code == 404
        assert http.post('/api/restock', json={'sku': sku}).status_code == 400
        assert http.post('/api/orders', json={'sku': sku, 'quantity': initial['stock'] + 1}).status_code == 400
        assert http.get(product).json() == initial
        order = http.post('/api/orders', json={'sku': sku, 'quantity': 3}).json()
        assert order == {'order_id': 1, 'total': 269.97}
        assert http.get(product).json()['stock'] == initial['stock'] - 3
        assert http.post('/api/restock', json={'sku': sku, 'quantity': 3}).json()['new_stock'] == initial['stock']
        for pct, expected in [(0, 89.99), (25, 67.49), (50, 45), (100, 0)]:
            assert http.get(f'/api/discount/{sku}?pct={pct}').json()['discounted'] == expected
        for pct in (-1, 101):
            assert http.get(f'/api/discount/{sku}?pct={pct}').status_code == 422


def test_payment_validation_conversion_and_refunds(monkeypatch):
    monkeypatch.setattr(payment, 'transactions', [])
    monkeypatch.setattr(payment, 'tx_counter', 0)
    body = {'card_number': '4111111111111111', 'amount': 9.2, 'currency': 'eur'}
    with TestClient(payment.app) as http:
        for invalid in [{'amount': x} for x in (0, -1, None, '42', False, 0.001, 10**10)] + [
            {'card_number': 'bad'}, {'currency': 'UNKNOWN'}, {'currency': []}, {'amount': 0.01, 'currency': 'JPY'},
        ]:
            assert http.post('/api/payments', json={**body, **invalid}).status_code == 400
        assert http.get('/api/payments').json()['transactions'] == []
        tx = http.post('/api/payments', json=body).json()
        assert tx['tx_id'] == 1 and tx['currency'] == 'EUR' and tx['usd_equivalent'] == 10
        assert 'card_number' not in tx
        second = http.post('/api/payments', json=dict(body, amount=1.005, currency='USD')).json()
        assert second['usd_equivalent'] == 1.01
        assert http.get('/api/revenue').json()['total_usd'] == 11.01
        assert http.post('/api/refund/1').json()['status'] == 'refunded'
        assert http.post('/api/refund/1').status_code == 400
        assert http.post('/api/refund/333').status_code == 404
        assert http.get('/api/revenue').json() == {'total_usd': 1.01, 'transaction_count': 1, 'refunded_count': 1}
        assert http.get('/api/payments?limit=0').status_code == 422


def test_metrics_follow_accepted_events_and_csv_preserves_data(monkeypatch):
    monkeypatch.setattr(analytics, 'metrics', deepcopy(analytics.metrics))
    monkeypatch.setattr(analytics, 'events', [])
    monkeypatch.setattr(analytics, 'event_counter', 0)
    with TestClient(analytics.app) as http:
        for invalid in ({'event': []}, {'event': ' '}, {'properties': None}, {'user_id': {}}):
            assert http.post('/api/events', json=invalid).status_code == 400
        assert http.get('/api/analytics/summary').json() == {'total_events': 0, 'avg_per_hour': 0}
        properties = {'value': 'quoted "text", line\nbreak'}
        for idx, name in enumerate(('page_view', 'Page View', 'signup', 'api_call', 'custom metric'), 1):
            event = http.post('/api/events', json={'event': name, 'properties': properties}).json()
            assert event['id'] == idx
        metrics = http.get('/api/metrics').json()['metrics']
        assert {k: v['count'] for k, v in metrics.items()} == {
            'page_views': 2, 'signups': 1, 'api_calls': 1, 'custom_metric': 1,
        }
        assert metrics['custom_metric']['last_value'] == event['timestamp']
        analytics.events[0]['timestamp'] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        assert http.get('/api/analytics/summary').json() == {'total_events': 5, 'avg_per_hour': 2.5}
        rows = list(csv.DictReader(io.StringIO(http.get('/api/export?format=csv').json()['csv'])))
        assert len(rows) == 5 and json.loads(rows[-1]['properties']) == properties
        assert http.get('/api/export?format=zip').status_code == 400


def test_notification_formatting_and_delivery_injection(monkeypatch):
    monkeypatch.setattr(notification, 'notification_log', [])
    monkeypatch.setattr(notification, 'notif_counter', 0)
    monkeypatch.setattr(notification, 'random', SimpleNamespace(random=lambda: 0))
    email = '/api/notifications/email'
    webhook = '/api/notifications/webhook'
    body = {'to': 'a@example.org', 'params': {'name': 'Alex', 'app': 'Inventory'}}
    with TestClient(notification.app) as http:
        for invalid in ({'to': None}, {'to': 'a @'}, {'params': []}, {'params': {'name': 'Alex'}}, {'template': {}}):
            assert http.post(email, json={**body, **invalid}).status_code == 400
        assert http.post(email, json=dict(body, template='missing')).status_code == 404
        for url in (None, 'http', 'https://', 'https://[', 'https://host:bad', 'http://foo bar', 'ftp://example.org'):
            assert http.post(webhook, json={'url': url}).status_code == 400
        assert http.get('/api/notifications').json()['notifications'] == []
        sent = http.post(email, json=body).json()
        assert sent['id'] == 1 and sent['body'] == 'Welcome to Inventory, Alex!'
        assert http.post(webhook, json={'url': 'https://example.org'}).json()['status'] == 'delivered'
    monkeypatch.setenv('AUTOCURE_INJECT_ERRORS', '1')
    with TestClient(notification.app) as http:
        assert http.get('/health').json()['inject_errors']
        assert http.post(webhook, json={'url': 'https://example.org'}).status_code == 504
        assert len(http.get('/api/notifications').json()['notifications']) == 2
    assert not notification.app.state.inject_errors


async def wait_until(condition):
    async def check():
        while not condition():
            await asyncio.sleep(0.02)
    await asyncio.wait_for(check(), timeout=10)


async def test_bounded_queue_cross_thread_reconnect_and_stop():
    received = []
    reconnect = asyncio.Event()

    async def sink(ws):
        if not received:
            for _ in range(2):
                received.append(json.loads(await ws.recv())['message'])
            return
        reconnect.set()
        received.append(json.loads(await ws.recv())['message'])
        await ws.send('invalid')
        await ws.send(json.dumps({'type': 'analysis_failed', 'user_id': 'demo'}))
        await ws.wait_closed()

    async with websockets.serve(sink, '127.0.0.1', 0) as server:
        url = f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}'
        handler = AutoCureHandler(url, capacity=2)
        logger = logging.Logger('thread')
        logger.addHandler(handler)
        try:
            for i in range(3):
                logger.info('buffered %d', i)
            assert handler.dropped == 1
            handler.start_background()
            handler.start_background()
            await asyncio.wait_for(reconnect.wait(), timeout=6)
            await asyncio.to_thread(logger.info, 'threaded')
            await wait_until(lambda: handler.last_result)
            assert handler.last_result['type'] == 'analysis_failed'
            assert received == ['buffered 1', 'buffered 2', 'threaded']
        finally:
            await asyncio.wait_for(handler.stop(), timeout=4)
            handler.close()
        assert not handler.is_connected


async def test_demo_streaming_defaults_and_repeat_lifespans(live_server, monkeypatch):
    monkeypatch.delenv('AUTOCURE_ENABLED')
    monkeypatch.setenv('AUTOCURE_WS', live_server.replace('http:', 'ws:') + '/ws/logs/{user_id}')
    for demo in (inventory, payment, analytics, notification):
        handlers = list(demo.logger.handlers)
        for _ in range(2):
            async with demo.app.router.lifespan_context(demo.app):
                handler = demo.app.state.autocure
                assert (handler is not None) == (demo in (inventory, payment))
                if handler:
                    await wait_until(lambda: handler.is_connected)
                assert not (await demo.health())['inject_errors']
            assert demo.logger.handlers == handlers and demo.app.state.autocure is None
            assert not handler or not handler.is_connected


async def test_all_demos_stream_real_tracebacks_and_receive_proposals(client, live_server, offline_server, monkeypatch):
    main, github, repo = offline_server
    monkeypatch.setenv('AUTOCURE_WS_BASE', live_server.replace('http:', 'ws:') + '/ws/logs/')
    monkeypatch.setenv('AUTOCURE_ENABLED', '1')
    monkeypatch.setenv('PUBLIC_URL', live_server)
    monkeypatch.setattr(payment, 'random', SimpleNamespace(choice=lambda _: 'CAD'))
    monkeypatch.setattr(notification, 'random', SimpleNamespace(choice=lambda _: 'invoice'))
    demos = [
        (inventory, inventory._maybe_index_error, 'IndexError'),
        (payment, payment._maybe_key_error, 'KeyError'),
        (notification, notification._maybe_template_missing, 'KeyError'),
        (analytics, analytics._maybe_div_zero, 'ZeroDivisionError'),
    ]
    (repo / 'demo_services').mkdir()
    with ExitStack() as stack:
        for demo, trigger, expected in demos:
            uid = f'{demo.logger.name}-svc'
            source = Path(demo.__file__)
            target = repo / 'demo_services' / source.name
            target.write_bytes(source.read_bytes())
            reg = await client.post('/api/v1/register', json={'user_id': uid, 'repo_url': 'https://github.com/test/repo'})
            assert reg.is_success
            await wait_until(lambda: uid in main.user_repos)
            base = stack.enter_context(serve_app(demo.app))
            handler = demo.app.state.autocure
            await wait_until(lambda: handler.is_connected)
            health = (await client.get(base + '/health')).json()
            assert health['service'] == demo.logger.name and health['autocure'] and not health['inject_errors']
            try:
                trigger()
            except Exception:
                demo.logger.exception('Controlled demo failure')
            else:
                pytest.fail('Expected the demo check to raise')
            await wait_until(lambda: handler.last_result)
            result = handler.last_result
            assert result['type'] == 'analysis_complete' and result['user_id'] == uid, result
            details = result['payload']
            assert details['error_type'] == expected and details['fix_proposals_count'] == 1
            assert details['ast_trace_available'] and not details['email_sent']
            logs = (await client.get(f'/api/v1/logs/{uid}')).json()['logs']
            record = next(log for log in logs if log['message'] == 'Controlled demo failure')
            path = f'demo_services/{source.name}'
            assert record['source_file'] == path and f'File "{path}"' in record['stack_trace']
            report = (await client.get('/api/v1/reports/' + details['report_id'])).json()
            assert report['source_file'] == path and report['line_number'] == record['line_number']
            proposal, = report['proposals']
            assert proposal['target_file'] == path
            assert source.read_text(encoding='utf-8').splitlines()[record['line_number'] - 1].strip() == proposal['original_code']
            assert 'Mock analysis' in (await client.get(details['report_url'])).text
            assert target.read_bytes() == source.read_bytes()
        assert (await client.get('/api/v1/connections')).json()['connected'] == 4
        github.publish_fixes.assert_not_awaited()
    await wait_until(lambda: not main.manager.active_connections)
    assert all(demo.app.state.autocure is None for demo, _, _ in demos)
