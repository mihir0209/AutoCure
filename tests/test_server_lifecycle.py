"""Exercise application state through ASGI lifespans and isolated SQLite stores."""
import asyncio
import json
import socket
import sqlite3
import struct
import sys
import threading
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from conftest import make_log, serve_app
from database.report_store import ReportStore, get_report_store, save_html_report
from database.token_store import get_token_store
from services.log_analyzer import LogAnalyzer
from utils.models import LogEntry


REG = dict(user_id='lifecycle', repo_url='https://github.com/example/lifecycle',
           repo_token='offline-placeholder', created_at='2026-01-01T10:00:00+00:00')


def test_entry_points_and_factories_share_state():
    import main
    import main_new
    from services import ai_analyzer, github_service

    assert main_new.app is main.app and main_new.manager is main.manager
    assert main.get_github_service() is github_service.get_github_service()
    assert main.get_ai_analyzer() is ai_analyzer.get_ai_analyzer()


def test_server_shuts_down_after_clients_reset_keepalive_sockets(offline_server):
    main, _, _ = offline_server
    # A browser can abort a keep-alive connection when navigating away. On
    # Windows the old server loop could hang in wait_closed() after this.
    linger = struct.pack('HH' if sys.platform == 'win32' else 'ii', 1, 0)
    with serve_app(main.app, loop=main.SERVER_LOOP) as address:
        url = urlsplit(address)
        for _ in range(3):
            with socket.create_connection((url.hostname, url.port), timeout=5) as client:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                client.sendall(b'GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n')
                assert client.recv(1024).startswith(b'HTTP/1.1 200')


def test_registration_survives_restart_and_store_failures(offline_server):
    main, github, _ = offline_server
    store = get_token_store()
    with TestClient(main.app, base_url='https://testserver:8123') as http:
        assert http.post('/login', data={'username': 'admin', 'password': 'admin'},
                         follow_redirects=False).status_code == 302
        with patch.object(store, 'create_registration', side_effect=OSError('disk full')):
            assert http.post('/api/v1/register', json=REG).status_code == 503
        assert 'lifecycle' not in main.user_registrations and 'lifecycle' not in main._registration_owners
        github.prepare_checkout.assert_not_awaited()
        registered = http.post('/api/v1/register', json=REG)
        assert registered.json()['websocket_url'] == 'wss://testserver:8123/ws/logs/lifecycle'
        assert http.post('/api/v1/register', json=REG).status_code == 409
    main.user_registrations.clear()
    main._registration_owners.clear()
    main.user_repos.clear()
    with TestClient(main.app) as http:
        assert main._registration_owners['lifecycle'] == 'admin'
        assert main.user_registrations['lifecycle'].repo_token == REG['repo_token']
        assert http.get('/api/v1/user/lifecycle').json()['registered_at'] == REG['created_at']
        assert http.get('/api/v1/repo/lifecycle/status').json()['status'] == 'ready'
        with patch.object(store, 'delete_registration', side_effect=OSError('unavailable')):
            assert http.delete('/api/v1/user/lifecycle').status_code == 503
        assert store.get_registration('lifecycle') and main._registration_owners['lifecycle'] == 'admin'
        with http.websocket_connect('/ws/logs/lifecycle') as ws:
            assert http.delete('/api/v1/user/lifecycle').status_code == 200
            assert ws.receive()['type'] == 'websocket.close'
        assert store.get_registration('lifecycle') is None
        assert 'lifecycle' not in main._registration_owners and 'lifecycle' not in main.user_repos
        assert http.get('/api/v1/user/lifecycle').status_code == 404


def test_blank_repository_or_base_is_rejected_before_cloning(offline_server):
    main, github, _ = offline_server
    with TestClient(main.app) as http:
        github.reset_mock()
        for field in ('repo_url', 'base_branch'):
            for value in ('', '  '):
                reg = dict(REG, user_id='blank-target', **{field: value})
                assert http.post('/api/v1/register', json=reg).status_code == 400
        assert get_token_store().get_registration('blank-target') is None
        github.prepare_checkout.assert_not_awaited()


def test_exception_context_isolated_by_service_and_flag():
    analyzer = LogAnalyzer()
    before = LogEntry(user_id='a', message='first')
    analyzer.analyze_log(before)
    analyzer.analyze_log(LogEntry(user_id='b', level='ERROR', message='IndexError: unrelated'))
    entry = LogEntry(user_id='a', level='FATAL', message='job failed', payload={'n': 1},
                     metadata={'autocure-try': True}, stack_trace='ValueError: first\n'
                     '  File "outer.py", line 3\n  File "inner.py", line 17\nIndexError: bad index')
    error = analyzer.analyze_log(entry)
    assert (error.error_type, error.source_file, error.line_number) == ('IndexError', 'inner.py', 17)
    assert error.is_autocure_try and error.original_payload == entry.payload
    assert analyzer.get_context_logs(error) == [before, entry]
    assert analyzer.get_related_errors(error) == []


def test_node_stack_maps_first_application_frame_with_qualified_function_name():
    trace = ('TypeError: missing item\n    at process.run (node:internal/test:1:2)\n'
             '    at Object.lookup (src/store.js:42:7)\n    at server.js:20:3')
    error = LogAnalyzer().analyze_log(LogEntry(level='ERROR', stack_trace=trace))
    assert (error.source_file, error.line_number, error.function_name) == ('src/store.js', 42, 'Object.lookup')


def test_malformed_frames_replacement_replication_and_failed_analysis(offline_server):
    main, github, _ = offline_server
    github.reset_mock()
    with TestClient(main.app) as http:
        assert http.post('/api/v1/register', json=dict(REG, user_id='frames')).is_success
        with http.websocket_connect('/ws/logs/frames') as old:
            with http.websocket_connect('/ws/logs/frames') as ws:
                assert old.receive()['type'] == 'websocket.close'
                ws.send_text('{')
                ws.send_bytes(b'\xff')
                ws.send_json({'level': 'invalid'})
                for _ in range(3):
                    assert ws.receive_json()['type'] == 'error'
                log = make_log('ERROR', 'ValueError: unsupported', 'processor.py', 2)
                for flag in ({'is_autocure_try': True}, {'payload': {'autocure-try': True}},
                             {'metadata': {'autocure-try': True}, 'payload': {'data': 0}}):
                    ws.send_json(dict(log, **flag))
                ws.send_bytes(json.dumps(log).encode())
                assert ws.receive_json()['type'] == 'error_received'
                result = ws.receive_json()
                assert result['type'] == 'analysis_complete' and result['payload']['fix_proposals_count'] == 0
                assert len(main.manager.log_buffers['frames']) == 4
                with patch.object(main.get_ai_analyzer(), 'analyze_error', side_effect=RuntimeError('fixture failure')):
                    ws.send_json(log)
                    assert ws.receive_json()['type'] == 'error_received'
                    assert ws.receive_json()['type'] == 'analysis_failed'
                ws.send_json(dict(log, source_file='missing.py'))
                assert ws.receive_json()['type'] == 'error_received'
                assert ws.receive_json()['type'] == 'error_ignored'
        assert 'frames' not in main.manager.websockets
        github.publish_fixes.assert_not_awaited()
    assert not main.manager.tasks and not main.manager.log_buffers and not main.manager.active_connections
    assert not main.manager.live_claims and not main.manager.live_claim_releases
    assert not main.manager._log_write_tails and not main.manager._log_write_failed


def test_manual_analysis_filters_replays_and_noise_before_limiting(offline_server):
    main, _, _ = offline_server
    with TestClient(main.app) as http, patch.object(main, 'analyze_error') as analyze:
        assert http.post('/api/v1/register', json=dict(REG, user_id='manual')).is_success
        for log in [LogEntry(level='ERROR', message='favicon.ico'),
                    LogEntry(level='ERROR', payload={'autocure-try': True}),
                    LogEntry(level='CRITICAL', metadata={'autocure-try': True}),
                    LogEntry(level='FATAL', is_autocure_try=True)]:
            main.manager.add_log('manual', log)
        assert http.post('/api/v1/analyze/manual').json()['status'] == 'no_errors'
        for i in range(6):
            main.manager.add_log('manual', LogEntry(level='ERROR', message=str(i)))
        main.manager.add_log('manual', LogEntry(level='ERROR', message='robots.txt'))
        assert http.post('/api/v1/analyze/manual').json()['error_count'] == 6
        assert [call.args[1].message for call in analyze.await_args_list] == list('12345')


async def test_queued_and_inflight_analyses_stay_with_original_registration(offline_server):
    main, _, _ = offline_server
    user_id = 'reassigned'
    reg = dict(REG, user_id=user_id)
    analyzer = main.get_ai_analyzer()
    original = analyzer.analyze_error
    started, release = asyncio.Event(), asyncio.Event()

    async def pause_analysis(**kwargs):
        started.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        return await original(**kwargs)

    async with main.app.router.lifespan_context(main.app), AsyncClient(
        transport=ASGITransport(app=main.app), base_url='http://testserver'
    ) as http:
        assert (await http.post('/api/v1/register', json=reg)).is_success
        for _ in range(2):
            main.manager.add_log(user_id, LogEntry(**make_log('ERROR', 'IndexError: empty', 'processor.py', 2)))
        with patch.object(analyzer, 'analyze_error', side_effect=pause_analysis) as analyze:
            pending = asyncio.create_task(http.post(f'/api/v1/analyze/{user_id}'))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                assert (await http.delete(f'/api/v1/user/{user_id}')).is_success
                replacement = dict(reg, repo_url='https://github.com/example/replacement')
                assert (await http.post('/api/v1/register', json=replacement)).is_success
            finally:
                release.set()
                assert (await pending).json()['error_count'] == 2
            assert get_report_store().count(user_id=user_id) == 0
            analyze.assert_awaited_once()


@pytest.mark.parametrize(('endpoint', 'payload'), [
    ('/api/v1/fix/apply/slow-request', {'fixes': [
        dict(target_file='processor.py', original_code='return items[index]', suggested_code='return None'),
    ]}),
    ('/api/v1/review/slow-request/branch', {'branch': 'example'}),
    ('/api/v1/review/slow-request/pr', {
        'pr_number': 17, 'pr_id': '17', 'title': 'Demo', 'source_branch': 'example',
        'target_branch': 'main', 'author': 'local',
    }),
])
async def test_replacement_during_request_cannot_receive_submitted_changes(offline_server, endpoint, payload):
    main, github, _ = offline_server
    reg = dict(REG, user_id='slow-request')
    async with main.app.router.lifespan_context(main.app), AsyncClient(
        transport=ASGITransport(app=main.app), base_url='http://testserver'
    ) as http:
        assert (await http.post('/api/v1/register', json=reg)).is_success

        async def delayed_body():
            yield b'{'
            assert (await http.delete('/api/v1/user/slow-request')).is_success
            replacement = dict(reg, repo_url='https://github.com/example/replacement')
            assert (await http.post('/api/v1/register', json=replacement)).is_success
            yield json.dumps(payload).encode()[1:]

        github.reset_mock()
        response = await http.post(endpoint, content=delayed_body(), headers={'Content-Type': 'application/json'})
        assert response.status_code == 409
        github.publish_fixes.assert_not_awaited()
        github.get_branch_diff.assert_not_awaited()
        github.get_pr_diff.assert_not_awaited()
        assert (await http.delete('/api/v1/user/slow-request')).is_success


async def test_manual_analysis_does_not_pick_up_logs_from_replacement(offline_server):
    main, _, _ = offline_server
    user_id = 'delayed-analysis'
    reg = dict(REG, user_id=user_id)
    async with main.app.router.lifespan_context(main.app), AsyncClient(
        transport=ASGITransport(app=main.app), base_url='http://testserver'
    ) as http:
        assert (await http.post('/api/v1/register', json=reg)).is_success

        async def delayed_rate_check(*args, **kwargs):
            assert (await http.delete(f'/api/v1/user/{user_id}')).is_success
            assert (await http.post('/api/v1/register', json=reg)).is_success
            main.manager.add_log(user_id, LogEntry(level='ERROR', message='new registration'))
            return True, 1

        with (patch('utils.cache.check_rate', side_effect=delayed_rate_check),
              patch.object(main, 'analyze_error') as analyze):
            response = await http.post(f'/api/v1/analyze/{user_id}')
            assert response.status_code == 409
            analyze.assert_not_awaited()


async def test_replaced_registration_discards_unfinished_review(offline_server):
    main, github, _ = offline_server
    reg = dict(REG, user_id='reviewing')
    async with main.app.router.lifespan_context(main.app), AsyncClient(
        transport=ASGITransport(app=main.app), base_url='http://testserver'
    ) as http:
        assert (await http.post('/api/v1/register', json=reg)).is_success

        async def delayed_diff(*args):
            assert (await http.delete('/api/v1/user/reviewing')).is_success
            assert (await http.post('/api/v1/register', json=reg)).is_success
            return {'files': [], 'author': 'fixture', 'patch': 'example'}

        with (patch.object(github, 'get_pr_diff', side_effect=delayed_diff) as diff,
              patch.object(github, 'post_pr_comment', return_value={'ok': True}) as comment):
            result = await http.post('/api/v1/review/reviewing/pr', json={
                'pr_number': 17, 'pr_id': '17', 'title': 'Demo', 'source_branch': 'example',
                'target_branch': 'main', 'author': 'local'})
            assert result.json()['status'] == 'queued'
            diff.assert_awaited_once()
            comment.assert_not_awaited()
        assert get_report_store().count(user_id='reviewing') == 0


def test_shutdown_cancels_inflight_analysis(offline_server):
    main, _, _ = offline_server
    running, stopped = threading.Event(), threading.Event()

    async def wait_for_shutdown(*args, **kwargs):
        running.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with patch.object(main, 'analyze_error', wait_for_shutdown), TestClient(main.app) as http:
        with http.websocket_connect('/ws/logs/inflight') as ws:
            ws.send_json(make_log('ERROR'))
            assert ws.receive_json()['type'] == 'error_received'
            assert running.wait(3)
    assert stopped.is_set() and not main.manager.tasks


def test_report_index_failure_collision_and_pagination(offline_server, tmp_path):
    main, _, _ = offline_server
    store = get_report_store()
    report = tmp_path / 'report.html'
    with patch.object(store, 'insert', side_effect=OSError('disk full')), pytest.raises(OSError):
        save_html_report(report, 'unindexed')
    assert not report.exists()
    report.write_text('independent')
    with pytest.raises(FileExistsError):
        save_html_report(report, 'collision')
    assert report.read_text() == 'independent'
    for i, score in enumerate((0.8, 8, 80)):
        save_html_report(tmp_path / f'{i}.html', 'saved', user_id='pagination', error_type='LookupError',
                         confidence=score)
    save_html_report(tmp_path / 'other.html', 'other', user_id='pagination', error_type='ValueError')
    reopened = ReportStore(store.db_path)
    assert [r.confidence for r in reopened.list_reports(user_id='pagination', error_type='Lookup')] == [0.8] * 3
    with TestClient(main.app) as http:
        data = http.get('/api/v1/reports?user_id=pagination&error_type=Lookup&limit=1&offset=1').json()
        assert data['total'] == 3 and len(data['reports']) == 1
        rid = data['reports'][0]['report_id']
        path = Path(store.get(rid).file_path)
        with patch.object(store, 'delete_with_file', side_effect=OSError('locked')):
            assert http.delete(f'/api/v1/reports/{rid}').status_code == 503
        assert path.exists() and store.get(rid)
        assert http.delete(f'/api/v1/reports/{rid}').is_success
        assert not path.exists() and not store.get(rid)


def save_proposal(tmp_path, user_id, target):
    return save_html_report(
        tmp_path / 'changes.html', 'review', user_id=user_id, proposals_count=1,
        publication_target=target,
        proposals_json=json.dumps([dict(target_file='processor.py', original_code='return items[index]',
                                        suggested_code='return None')]),
    )


def test_legacy_reports_remain_readable_and_require_fresh_analysis(offline_server, tmp_path):
    from database import report_store

    main, github, _ = offline_server
    db = tmp_path / 'legacy.db'
    html = tmp_path / 'legacy.html'
    html.write_text('Original report', encoding='utf-8')
    edits = [dict(target_file='processor.py', original_code='return items[index]', suggested_code='return None')]
    with closing(sqlite3.connect(db)) as conn:
        conn.execute('''CREATE TABLE reports (
            report_id TEXT PRIMARY KEY, user_id TEXT, error_type TEXT, severity TEXT, confidence REAL,
            root_cause TEXT, source_file TEXT, line_number INTEGER, file_path TEXT, file_name TEXT,
            report_type TEXT, proposals_count INTEGER, proposals_json TEXT, created_at TEXT,
            branch_name TEXT, branch_url TEXT, compare_url TEXT, fix_status TEXT)''')
        conn.execute('''INSERT INTO reports VALUES (
            'legacy', 'migrated', 'IndexError', 'high', 0.95, 'Empty list', 'processor.py', 2,
            ?, ?, 'analysis', 1, ?, '2026-01-02', 'review/old', '', '', 'failed')''',
            (str(html), html.name, json.dumps(edits)))
        conn.commit()

    with patch.object(report_store, '_store', ReportStore(db)), TestClient(main.app) as http:
        assert http.post('/api/v1/register', json=dict(REG, user_id='migrated')).is_success
        old = http.get('/api/v1/reports/legacy').json()
        assert old['proposals'] == edits and old['branch_name'] == 'review/old'
        assert http.get(old['view_url']).text == 'Original report'
        assert 'Analyze the error again' in old['publication_blocker']
        github.reset_mock()
        endpoint = '/api/v1/fix/apply/migrated'
        denied = http.post(endpoint, json={'report_id': 'legacy'})
        assert denied.status_code == 409 and denied.json()['detail'] == old['publication_blocker']
        github.publish_fixes.assert_not_awaited()

        with http.websocket_connect('/ws/logs/migrated') as ws:
            ws.send_json(make_log('ERROR', 'IndexError: list index out of range', 'processor.py', 2))
            assert ws.receive_json()['type'] == 'error_received'
            fresh = ws.receive_json()['payload']['report_id']
        assert not http.get(f'/api/v1/reports/{fresh}').json()['publication_blocker']
        assert http.post(endpoint, json={'report_id': fresh}).is_success
        github.publish_fixes.assert_awaited_once()
        assert http.delete('/api/v1/user/migrated').is_success

    reopened = ReportStore(db)
    assert reopened.get('legacy').fix_status == 'failed' and not reopened.get('legacy').publication_target
    assert reopened.get(fresh).fix_status == 'pushed' and reopened.get(fresh).publication_target


async def test_concurrent_publication_cannot_overwrite_the_successful_branch(offline_server, tmp_path):
    main, github, _ = offline_server
    started, release = asyncio.Event(), asyncio.Event()

    async def publish(user_id, base, branch, *args, **kwargs):
        if branch != 'review/first':
            return None
        started.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        return 'abc123'

    async with main.app.router.lifespan_context(main.app), AsyncClient(
        transport=ASGITransport(app=main.app), base_url='http://testserver'
    ) as http:
        assert (await http.post('/api/v1/register', json=dict(REG, user_id='concurrent'))).is_success
        report_id = save_proposal(tmp_path, 'concurrent', main._publication_target(main.user_registrations['concurrent']))
        with patch.object(github, 'publish_fixes', side_effect=publish) as push:
            first = asyncio.create_task(http.post('/api/v1/fix/apply/concurrent',
                                                  json=dict(report_id=report_id, branch_name='review/first')))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                report = (await http.get(f'/api/v1/reports/{report_id}')).json()
                listing = (await http.get('/api/v1/reports?user_id=concurrent')).json()
                assert report['publishing'] and listing['reports'][0]['publishing']
                second = await http.post('/api/v1/repo/concurrent/apply-fix',
                                         json=dict(report_id=report_id, branch_name='review/second'))
                deletion = await http.delete(f'/api/v1/reports/{report_id}')
            finally:
                release.set()
                result = await first
            assert result.json()['status'] == 'queued'
            assert second.status_code == deletion.status_code == 409
            push.assert_awaited_once()
        record = get_report_store().get(report_id)
        assert (record.fix_status, record.branch_name) == ('pushed', 'review/first')
        assert not (await http.get(f'/api/v1/reports/{report_id}')).json()['publishing']
        assert (await http.delete(f'/api/v1/reports/{report_id}')).is_success


@pytest.mark.parametrize('phase', ['response', 'publication'])
async def test_interrupted_publication_allows_retry(offline_server, tmp_path, phase):
    main, github, _ = offline_server
    user_id = f'interrupted-{phase}'
    endpoint = f'/api/v1/fix/apply/{user_id}'

    async def interrupted_send(scope, receive, send):
        async def disconnect(message):
            if message['type'] == 'http.response.body':
                raise ConnectionResetError('Client disconnected')
            await send(message)

        await main.app(scope, receive, disconnect)

    async with main.app.router.lifespan_context(main.app), AsyncClient(
        transport=ASGITransport(app=main.app), base_url='http://testserver'
    ) as http:
        assert (await http.post('/api/v1/register', json=dict(REG, user_id=user_id))).is_success
        report_id = save_proposal(tmp_path, user_id, main._publication_target(main.user_registrations[user_id]))
        payload = {'report_id': report_id}
        with patch.object(github, 'publish_fixes', side_effect=asyncio.CancelledError) as push:
            if phase == 'response':
                async with AsyncClient(transport=ASGITransport(app=interrupted_send), base_url=http.base_url) as abort:
                    with pytest.raises(ConnectionResetError):
                        await abort.post(endpoint, json=payload)
                push.assert_not_awaited()
            else:
                with pytest.raises(asyncio.CancelledError):
                    await http.post(endpoint, json=payload)
                push.assert_awaited_once()
        assert not (await http.get(f'/api/v1/reports/{report_id}')).json()['publishing']
        assert (await http.post(endpoint, json=payload)).is_success
        assert get_report_store().get(report_id).fix_status == 'pushed'


def test_reviews_produce_retrievable_reports(offline_server):
    main, github, _ = offline_server
    diff = {'files': [], 'author': 'fixture', 'patch': 'example'}
    github.get_branch_diff = AsyncMock(return_value=diff)
    github.get_pr_diff = AsyncMock(return_value=diff)
    github.get_commit_diff = AsyncMock(return_value=diff)
    github.post_pr_comment = AsyncMock(return_value={'ok': True})
    github.post_commit_comment = AsyncMock(return_value={'ok': True})
    with TestClient(main.app) as http:
        assert http.post('/api/v1/register', json=dict(REG, user_id='review', repo_url='https://github.com/test/review')).is_success
        assert http.post('/api/v1/review/review/branch', json={'branch': 'feature/demo'}).json()['status'] == 'queued'
        assert http.post('/api/v1/review/review/pr', json={
            'pr_number': 17, 'pr_id': '17', 'title': 'Demo', 'source_branch': 'example',
            'target_branch': 'main', 'author': 'local'}).json()['status'] == 'queued'
        webhook = http.post('/api/v1/webhook/github', headers={'X-GitHub-Event': 'pull_request'}, json={
            'action': 'opened', 'repository': {'html_url': 'https://github.com/test/review'},
            'pull_request': {'id': 18, 'number': 18, 'title': 'Webhook', 'head': {'ref': 'feature'},
                             'base': {'ref': 'main'}, 'user': {'login': 'local'}}})
        assert webhook.json()['status'] == 'received'
        push = http.post('/api/v1/webhook/github', headers={'X-GitHub-Event': 'push'}, json={
            'repository': {'html_url': 'https://github.com/test/review.git'}, 'ref': 'refs/heads/main',
            'commits': [{'id': 'a' * 40, 'message': 'local change'}]})
        assert push.json()['matched_user'] == 'review'
        reports = http.get('/api/v1/reports?user_id=review&report_type=review').json()['reports']
        assert {r['error_type'] for r in reports} == {
            'Branch Review: feature/demo', 'PR Review: #17', 'PR Review: #18', 'Code Review: local change',
        }
        for record in reports:
            assert record['proposals_count'] == 0
            assert 'Mock' in http.get(record['view_url']).text
        assert [call.kwargs['pr_number'] for call in github.post_pr_comment.await_args_list] == [17, 18]
        github.post_commit_comment.assert_awaited_once()
