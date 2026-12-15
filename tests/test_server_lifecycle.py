"""Exercise application state through ASGI lifespans and isolated SQLite stores."""
import asyncio
import json
import socket
import struct
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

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
        with patch.object(store, 'save_registration', side_effect=OSError('disk full')):
            assert http.post('/api/v1/register', json=REG).status_code == 503
        assert 'lifecycle' not in main.user_registrations and 'lifecycle' not in main._registration_owners
        github.clone_repository.assert_not_awaited()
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
        push = http.post('/api/v1/webhook/github', headers={'X-GitHub-Event': 'push'}, json={
            'repository': {'html_url': 'https://github.com/test/review.git'}, 'ref': 'refs/heads/main',
            'commits': [{'id': 'a' * 40, 'message': 'local change'}]})
        assert push.json()['matched_user'] == 'review'
        reports = http.get('/api/v1/reports?user_id=review&report_type=review').json()['reports']
        assert {r['error_type'] for r in reports} == {'Branch Review: feature/demo', 'PR Review: #17',
                                                    'Code Review: local change'}
        for record in reports:
            assert record['proposals_count'] == 0
            assert 'Mock' in http.get(record['view_url']).text
        github.post_pr_comment.assert_awaited_once()
        github.post_commit_comment.assert_awaited_once()
