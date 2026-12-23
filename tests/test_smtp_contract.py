"""Exercise SMTP client and peer checks offline, without installing an audit hook."""

import asyncio
from pathlib import Path
import smtplib
import ssl
from unittest.mock import ANY, AsyncMock, Mock, call, patch

import pytest

from config import EmailConfig
from database import report_store
from services import email_service
from utils.models import DetectedError, RootCauseAnalysis


@pytest.fixture
def mail():
    config = EmailConfig(smtp_server='127.0.0.1', smtp_port=2525, enable_notifications=True,
                         sender_email='sender@mail.invalid', sender_password='synthetic-credential')
    return email_service.EmailService(config)


@pytest.fixture
def transport():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with (patch.object(smtplib, 'SMTP', autospec=True) as connect,
          patch.object(ssl, 'create_default_context', return_value=context) as factory):
        connect.return_value.__enter__.return_value = connect.return_value
        yield connect, factory


async def test_verified_starttls_before_credentials_and_message(mail, transport, caplog):
    connect, factory = transport
    assert await mail.send_generic_email('dev@mail.invalid', 'Subject', '<p>Body</p>') is True
    connect.assert_called_once_with('127.0.0.1', 2525, timeout=10)
    factory.assert_called_once_with()
    context = factory.return_value
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    server = connect.return_value
    assert server.method_calls == [call.starttls(context=context),
                                   call.login(mail.config.sender_email, mail.config.sender_password),
                                   call.send_message(ANY)]
    server.__exit__.assert_called_once_with(None, None, None)
    assert caplog.messages == ['Email sent']


@pytest.mark.parametrize('stage, error, calls', [
    ('connect', TimeoutError('sensitive reply'), []),
    ('starttls', smtplib.SMTPNotSupportedError('sensitive reply'), ['starttls']),
    ('starttls', smtplib.SMTPResponseException(454, b'sensitive reply'), ['starttls']),
    ('starttls', ssl.SSLCertVerificationError('sensitive reply'), ['starttls']),
    ('login', smtplib.SMTPAuthenticationError(535, b'sensitive reply'), ['starttls', 'login']),
    ('send_message', smtplib.SMTPDataError(554, b'sensitive reply'), ['starttls', 'login', 'send_message']),
])
async def test_failure_stops_and_logs_only_exception_class(mail, transport, caplog, stage, error, calls):
    connect, _ = transport
    server = connect.return_value
    failing_call = connect if stage == 'connect' else getattr(server, stage)
    failing_call.side_effect = error
    assert await mail.send_generic_email('dev@mail.invalid', 'Subject', 'Body') is False
    connect.assert_called_once()
    assert [method for method, _, _ in server.method_calls] == calls
    assert caplog.messages == [f'Failed to send email: {type(error).__name__}']
    assert not caplog.records[0].exc_info and 'sensitive reply' not in caplog.text


@pytest.mark.parametrize('setting', ['enable_notifications', 'sender_email', 'sender_password', 'tls-error'])
async def test_report_survives_skipped_or_failed_mail(mail, transport, monkeypatch, tmp_path, setting):
    connect, _ = transport
    monkeypatch.setenv('PUBLIC_URL', 'https://reports.invalid/')
    monkeypatch.setattr(email_service, 'REPORTS_DIR', tmp_path)
    store = report_store.ReportStore(tmp_path / 'reports.db')
    monkeypatch.setattr(report_store, '_store', store)
    if setting == 'tls-error':
        connect.return_value.starttls.side_effect = ssl.SSLCertVerificationError()
    else:
        setattr(mail.config, setting, False if setting == 'enable_notifications' else '')
    analysis = RootCauseAnalysis(error=DetectedError(error_type='IndexError'), root_cause='Empty catalog')
    saved = await mail.send_analysis_email('dev@mail.invalid', analysis, [])
    assert connect.call_count == int(setting == 'tls-error')
    assert saved['email_sent'] is False
    assert saved['report_url'] == f"https://reports.invalid/api/v1/reports/{saved['report_id']}/view"
    assert store.get(saved['report_id']).file_path == saved['report_path']
    assert 'Empty catalog' in Path(saved['report_path']).read_text(encoding='utf-8')


@pytest.fixture
def smtp(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from integration import smtp
    return smtp


@pytest.mark.parametrize('error', [RuntimeError('sensitive reply'), TimeoutError(), asyncio.CancelledError()])
def test_handler_failures_cannot_pass_as_refusals(smtp, error):
    with pytest.raises(AssertionError, match='^SMTP handler failed$'):
        smtp._check_case('auth-refusal', [error], audited=1)


def test_untrusted_client_keeps_verification_and_reraises(smtp):
    observed = Mock()
    context = smtp._untrusted_context(observed)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    error = ssl.SSLCertVerificationError()
    with (patch.object(ssl.SSLSocket, 'do_handshake', side_effect=error),
          pytest.raises(ssl.SSLCertVerificationError) as caught):
        context.sslsocket_class.do_handshake(Mock(spec=context.sslsocket_class))
    assert caught.value is error
    observed.wait.assert_called_once_with(timeout=5)


@pytest.mark.parametrize('error', [ConnectionResetError(), ssl.SSLError()])
async def test_untrusted_requires_specific_peer_alert(smtp, error):
    reader = asyncio.StreamReader()
    reader.feed_data(b'ehlo client.invalid\r\nSTARTTLS\r\n')
    reader.feed_eof()
    writer = Mock(drain=AsyncMock(), start_tls=AsyncMock(side_effect=error))
    observed = Mock()
    with pytest.raises(type(error)):
        await smtp._session(reader, writer, None, 'untrusted', observed)
    observed.set.assert_not_called()


@pytest.mark.parametrize('case, outcomes, audited', [
    ('auth-refusal', [('STARTTLS', 454)], 1),
    ('auth-refusal', [('AUTH', 454)], 1),
    ('untrusted', [('STARTTLS', 220)], 1),
    ('data-refusal', [('DATA', 554, object())], 1),
    ('success', [('DATA', 250)], 1),
    ('disabled', [('STARTTLS', 454)], 1),
    ('missing-credentials', [], 1),
    ('tls-refusal', [], 0),
    ('tls-refusal', [('STARTTLS', 454)], 0),
    ('tls-refusal', [('STARTTLS', 454)] * 2, 2),
])
def test_peer_rejects_wrong_stage_reply_acceptance_or_count(smtp, case, outcomes, audited):
    with pytest.raises(AssertionError):
        smtp._check_case(case, [smtp._Outcome(*fields) for fields in outcomes], audited)


@pytest.mark.parametrize('cleanup_error', [False, True])
async def test_peer_requires_clean_close_after_expected_refusal(smtp, cleanup_error):
    reader = asyncio.StreamReader()
    reader.feed_data(b'ehlo client.invalid\r\nSTARTTLS\r\nQUIT\r\n')
    reader.feed_eof()
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
    if cleanup_error:
        writer.wait_closed.side_effect = RuntimeError('sensitive reply')
    results = await asyncio.gather(smtp._session(reader, writer, None, 'tls-refusal'), return_exceptions=True)
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()
    if cleanup_error:
        with pytest.raises(AssertionError, match='^SMTP handler failed$'):
            smtp._check_case('tls-refusal', results, audited=1)
    else:
        smtp._check_case('tls-refusal', results, audited=1)


@pytest.mark.parametrize('extra', [b'AUTH PLAIN', b'MAIL FROM:<sender@mail.invalid>', b'DATA'])
async def test_peer_rejects_commands_after_refusal(smtp, extra):
    reader = asyncio.StreamReader()
    reader.feed_data(b'ehlo client.invalid\r\nSTARTTLS\r\nRSET\r\n' + extra + b'\r\n')
    reader.feed_eof()
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
    with pytest.raises(AssertionError, match='Unexpected traffic'):
        await smtp._session(reader, writer, None, 'tls-refusal')
    writer.transport.abort.assert_called_once()
