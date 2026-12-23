"""Notification failures must not hide saved work or disclose recipients."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import BackgroundTasks

from conftest import make_log
from utils.models import CodeReviewResult, LogEntry, PRInfo, UserRegistration


@pytest.fixture
def delivery(offline_server, monkeypatch):
    main, _, _ = offline_server
    registration = UserRegistration(user_id='notice', repo_token='fixture', repo_url='https://example.invalid/u/r',
                                    email='user@example.invalid',
                                    notification_email='private@example.invalid')
    mail = AsyncMock()
    monkeypatch.setattr(main, 'get_email_service', lambda: mail)
    monkeypatch.setitem(main.user_registrations, registration.user_id, registration)
    monkeypatch.setattr(main.get_config().email, 'enable_notifications', True)
    monkeypatch.setattr(main.get_config().email, 'admin_email', 'admin@example.invalid')
    return main, registration, mail


@pytest.mark.parametrize('outcome', [False, True, 'disabled', 'missing', 'error'])
async def test_review_only_logs_a_failed_attempt(delivery, caplog, outcome):
    main, registration, mail = delivery
    config = main.get_config().email
    if outcome == 'disabled':
        config.enable_notifications = False
    if outcome == 'missing':
        registration.notification_email = registration.email = config.admin_email = ''
    if outcome == 'error':
        mail.send_code_review_email.side_effect = RuntimeError('private@example.invalid')
    mail.send_code_review_email.return_value = outcome
    review = object()
    await main._notify_review(registration, review, mail)
    if outcome in ('disabled', 'missing'):
        mail.send_code_review_email.assert_not_awaited()
    else:
        mail.send_code_review_email.assert_awaited_once_with(to_email=registration.notification_email, review=review)
    messages = [r.getMessage() for r in caplog.records if r.name == 'server']
    assert messages == {False: ['Review notification was not sent'],
                        'error': ['Review notification failed: RuntimeError']}.get(outcome, [])


async def test_review_cancellation_propagates(delivery):
    main, registration, mail = delivery
    mail.send_code_review_email.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await main._notify_review(registration, object(), mail)


@pytest.mark.parametrize('route', ['branch', 'pr', 'push'])
async def test_failed_notification_preserves_review_and_completion(delivery, caplog, monkeypatch, route):
    main, registration, mail = delivery
    uid = registration.user_id
    pr = PRInfo(pr_id='1', pr_number=1, title='Fixture', source_branch='topic', target_branch='main', author='user')
    review = CodeReviewResult(pr_info=pr, summary='Saved offline')
    github = Mock()
    github._parse_repo_url.return_value = ('example.invalid', 'u', 'r')
    github.get_branch_diff = github.get_commit_diff = github.get_pr_diff = AsyncMock(return_value={'author': 'user'})
    github.post_pr_comment = github.post_commit_comment = AsyncMock(return_value={'ok': True})
    monkeypatch.setattr(main, 'get_github_service', lambda: github)
    monkeypatch.setattr(main, '_review_changes', AsyncMock(return_value=review))
    send = AsyncMock()
    monkeypatch.setattr(main.manager, 'send_message' if route == 'pr' else 'broadcast_dashboard', send)
    mail._build_review_email = Mock(return_value='<p>Saved offline</p>')
    mail.send_code_review_email.return_value = False
    tasks = BackgroundTasks()
    if route == 'push':
        payload = {'repository': {'html_url': registration.repo_url}, 'ref': 'refs/heads/main',
                   'commits': [{'id': 'a' * 40, 'message': 'sample'}]}
        request = SimpleNamespace(body=AsyncMock(return_value=json.dumps(payload).encode()),
                                  headers={'X-GitHub-Event': 'push'})
        assert (await main.github_webhook(request, tasks))['matched_user'] == uid
    else:
        request = SimpleNamespace(state=SimpleNamespace(registration=registration),
                                  json=AsyncMock(return_value={'branch': 'topic'}))
        if route == 'branch':
            await main.review_branch(uid, request, tasks)
        else:
            await main.review_pull_request(uid, request, pr, tasks)
    await tasks()
    mail.send_code_review_email.assert_awaited_once_with(to_email=registration.notification_email, review=review)
    send.assert_awaited_once()
    event = send.await_args.args[-1]
    if route == 'pr':
        assert event.type == 'review_complete' and event.user_id == uid
        event = event.payload
    else:
        assert event['type'] == 'review_complete' and event['user_id'] == uid
    saved = main.get_report_store().get(event['report_id'])
    assert saved.user_id == uid and saved.report_type == 'review'
    assert caplog.text.count('Review notification was not sent') == 1
    assert 'email sent' not in caplog.text.lower() and 'private@example.invalid' not in caplog.text


@pytest.mark.parametrize('sent', [True, False])
async def test_analysis_keeps_delivery_flag_private_to_result(delivery, caplog, monkeypatch, sent):
    main, registration, mail = delivery
    mail.send_analysis_email.return_value = dict(report_id='saved', report_url='/report', email_sent=sent)
    send = AsyncMock()
    monkeypatch.setattr(main.manager, 'send_message', send)
    await main.analyze_error(registration.user_id, LogEntry(**make_log('ERROR', 'ValueError: invalid name')))
    assert mail.send_analysis_email.await_args.kwargs['to_email'] == registration.notification_email
    uid, message = send.await_args.args
    assert uid == registration.user_id and message.type == 'analysis_complete'
    assert message.payload['report_id'] == 'saved' and message.payload['email_sent'] is sent
    assert 'email sent' not in caplog.text.lower() and '@example.invalid' not in caplog.text


@pytest.mark.parametrize('exists', [False, True])
async def test_model_location_stays_out_of_application_logs(delivery, tmp_path, caplog, monkeypatch, exists):
    from utils.models import RootCauseAnalysis

    main, registration, mail = delivery
    (tmp_path / 'processor.py').write_text('def pick(data):\n    return data[0]\n')
    pin = 'private-location.py'
    if exists:
        (tmp_path / pin).write_text('value = 1\n')
    monkeypatch.setitem(main.user_repos, registration.user_id, SimpleNamespace(local_path=str(tmp_path)))
    analyzer = AsyncMock()
    analyzer.analyze_error.side_effect = lambda error, **kw: RootCauseAnalysis(
        error=error, confidence=0, error_pin_file=pin, error_pin_line=1, error_pin_reason='private-explanation')
    monkeypatch.setattr(main, 'get_ai_analyzer', lambda: analyzer)
    monkeypatch.setattr(main.manager, 'send_message', AsyncMock())
    mail.send_analysis_email.return_value = dict(report_id='saved', email_sent=False)
    await main.analyze_error(registration.user_id,
                             LogEntry(**make_log('ERROR', 'IndexError: empty', 'processor.py', 2)))
    saved = mail.send_analysis_email.await_args.kwargs
    assert saved['analysis'].error_pin_file == pin
    if exists:
        assert saved['ast_trace'].pin_file == pin
    assert 'AI suggested a source location' in caplog.text
    assert pin not in caplog.text and 'private-explanation' not in caplog.text


async def test_published_fix_notification_logs_exception_class_only(delivery, caplog, monkeypatch):
    main, registration, mail = delivery
    monkeypatch.setitem(main.user_repos, registration.user_id, object())
    mail.send_generic_email.side_effect = OSError('private@example.invalid')
    fixes = [dict(target_file='processor.py', original_code='return old', suggested_code='return new')]
    request = SimpleNamespace(state=SimpleNamespace(registration=registration),
                              json=AsyncMock(return_value={'fixes': fixes}))
    tasks = BackgroundTasks()
    await main.apply_fix_proposal(registration.user_id, request, tasks)
    await tasks()
    mail.send_generic_email.assert_awaited_once()
    assert 'Fix notification failed: OSError' in caplog.text and '@example.invalid' not in caplog.text
