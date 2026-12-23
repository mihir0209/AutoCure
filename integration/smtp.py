"""Exercise report delivery through one disposable, non-relaying STARTTLS peer."""

import asyncio
import base64
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from functools import partial
from ipaddress import ip_address
from pathlib import Path
import smtplib
import socket
import sqlite3
import ssl
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from config import EmailConfig, get_config
from database.report_store import DB_PATH
from integration.peers import restrict_to
from services.email_service import EmailService
from utils.models import DetectedError, RootCauseAnalysis

HOST = '127.0.0.1'
CLIENT = 'client.invalid'
SENDER = 'sender@example.invalid'
RECIPIENT = 'reader@example.invalid'
PASSWORD = 'synthetic-smtp-password'
CAUSE = 'The synthetic catalog is empty.'
EXPECTED = {
    'disabled': None,
    'missing-credentials': None,
    'tls-refusal': ('STARTTLS', 454),
    'untrusted': ('TLS-failed', 220),
    'auth-refusal': ('AUTH', 535),
    'data-refusal': ('DATA', 554),
    'success': ('DATA', 250),
}


def _server_tls(root):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'smtp.invalid')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().issuer_name(name).subject_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address(HOST))]), critical=False)
            .sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with TemporaryDirectory(dir=root) as private:
        chain = Path(private) / 'smtp.pem'
        chain.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()) + pem)
        context.load_cert_chain(chain)
    return context, pem.decode('ascii')


@dataclass(frozen=True)
class _Outcome:
    stage: str
    code: int
    message: EmailMessage | None = field(default=None, repr=False)


async def _transaction(reader, writer, tls, case, rejected):
    async def expect(command):
        line = await reader.readline()
        verb, space, args = line.decode('ascii').partition(' ')
        assert verb.upper() + space + args == command + '\r\n', 'Unexpected SMTP command'

    async def reply(code, text='OK'):
        writer.write(f'{code} {text}\r\n'.encode('ascii'))
        await writer.drain()
        return code

    await reply(220, 'smtp.invalid')
    await expect(f'EHLO {CLIENT}')
    writer.write(b'250-smtp.invalid\r\n')
    await reply(250, 'STARTTLS')
    await expect('STARTTLS')
    if case == 'tls-refusal':
        return _Outcome('STARTTLS', await reply(454, 'TLS unavailable'))

    code = await reply(220, 'Ready for TLS')
    try:
        await writer.start_tls(tls)
    except ssl.SSLError as exc:
        if case != 'untrusted' or getattr(exc, 'reason', None) != 'TLSV1_ALERT_UNKNOWN_CA':
            raise
        rejected.set()
        return _Outcome('TLS-failed', code)

    await expect(f'EHLO {CLIENT}')
    writer.write(b'250-smtp.invalid\r\n')
    await reply(250, 'AUTH PLAIN')
    credentials = base64.b64encode(f'\0{SENDER}\0{PASSWORD}'.encode()).decode('ascii')
    await expect(f'AUTH PLAIN {credentials}')
    if case == 'auth-refusal':
        return _Outcome('AUTH', await reply(535, 'Authentication refused'))
    await reply(235)
    await expect(f'MAIL FROM:<{SENDER}>')
    await reply(250)
    await expect(f'RCPT TO:<{RECIPIENT}>')
    await reply(250)
    await expect('DATA')
    if case == 'data-refusal':
        return _Outcome('DATA', await reply(554, 'Message refused'))
    await reply(354, 'Send message')
    data = await reader.readuntil(b'\r\n.\r\n')
    message = BytesParser(policy=policy.SMTP.clone(raise_on_defect=True)).parsebytes(
        data[:-3].replace(b'\r\n..', b'\r\n.'))
    return _Outcome('DATA', await reply(250), message)


async def _session(reader, writer, tls, case, rejected=None):
    try:
        async with asyncio.timeout(15):
            outcome = await _transaction(reader, writer, tls, case, rejected)
            if outcome.stage != 'TLS-failed':
                # A refusal may be followed only by cleanup, never another attempt.
                command = await reader.readline()
                if command.upper() == b'RSET\r\n':
                    writer.write(b'250 OK\r\n')
                    await writer.drain()
                    command = await reader.readline()
                if command.upper() == b'QUIT\r\n':
                    writer.write(b'221 Bye\r\n')
                    await writer.drain()
                    command = await reader.readline()
                assert not command, 'Unexpected traffic after SMTP outcome'
            writer.close()
            try:
                await writer.wait_closed()
            except ssl.SSLError as exc:
                # asyncio can surface the handshake alert again on close.
                if outcome.stage != 'TLS-failed' or getattr(exc, 'reason', None) != 'TLSV1_ALERT_UNKNOWN_CA':
                    raise
            return outcome
    except BaseException:
        writer.transport.abort()
        raise


def _untrusted_context(rejected):
    # On Windows closing the failed client socket immediately can reset TCP
    # before the peer reads the alert. Keep it open in the SMTP executor until
    # the independent sink observes unknown_ca. Always propagate the TLS error.
    class ObservedSocket(ssl.SSLSocket):
        def do_handshake(self, block=False):
            try:
                super().do_handshake(block)
            except ssl.SSLCertVerificationError:
                rejected.wait(timeout=5)
                raise

    context = ssl.create_default_context()
    context.sslsocket_class = ObservedSocket
    return context


async def _deliver(case, port, certificate, rejected):
    config = EmailConfig(smtp_server=HOST, smtp_port=port, sender_email=SENDER,
                         sender_password='' if case == 'missing-credentials' else PASSWORD,
                         enable_notifications=case != 'disabled')
    error = DetectedError(error_type='IndexError', message='No catalog item', source_file='catalog.py')
    analysis = RootCauseAnalysis(error=error, root_cause=CAUSE, confidence=0.9)
    # Keep the real SMTP client and verification defaults. Avoid getfqdn() and
    # supply only the ephemeral certificate in the cases that should trust it.
    client = partial(smtplib.SMTP, local_hostname=CLIENT)
    context = (_untrusted_context(rejected) if case == 'untrusted'
               else ssl.create_default_context(cadata=certificate))
    with patch.object(smtplib, 'SMTP', client), patch.object(ssl, 'create_default_context', return_value=context):
        return await EmailService(config).send_analysis_email(RECIPIENT, analysis, [], user_id=case)


def _check_case(case, outcomes, audited):
    if any(isinstance(result, BaseException) for result in outcomes):
        raise AssertionError('SMTP handler failed')
    expected = EXPECTED[case]
    assert len(outcomes) == audited == int(expected is not None), 'Unexpected SMTP connection count'
    if outcomes:
        outcome, = outcomes
        assert (outcome.stage, outcome.code) == expected, 'Wrong SMTP stage or reply'
        assert (outcome.message is not None) == (case == 'success'), 'Unexpected SMTP acceptance'


def _check_report(case, saved, message):
    assert saved['email_sent'] is (case == 'success')
    report_id = saved['report_id']
    url = f'http://localhost:{get_config().server.port}/api/v1/reports/{report_id}/view'
    assert saved['report_url'] == url
    with closing(sqlite3.connect(DB_PATH)) as db:
        row = db.execute('SELECT user_id, file_path, error_type, root_cause FROM reports WHERE report_id=?',
                         (report_id,)).fetchone()
    assert row == (case, saved['report_path'], 'IndexError', CAUSE)
    assert CAUSE in Path(saved['report_path']).read_text(encoding='utf-8')
    if message is not None:
        assert message['From'] == SENDER and message['To'] == RECIPIENT
        assert message['Subject'] == '[AutoCure] Error Analysis: IndexError'
        body = message.get_body(preferencelist=('html',))
        assert body is not None and body.get_content_type() == 'text/html'
        html = body.get_content()
        assert CAUSE in html and 'No catalog item' in html and f'href="{url}"' in html


async def _scenario(ctx):
    tls, certificate = _server_tls(ctx.root)
    rejected = Event()
    handlers = defaultdict(list)
    deliveries = {}
    case = None

    def connected(reader, writer):
        handlers[case].append(asyncio.create_task(_session(reader, writer, tls, case, rejected)))

    with socket.socket() as listener:
        listener.bind((HOST, 0))
        port = listener.getsockname()[1]
        with restrict_to(port) as connections:
            try:
                async with await asyncio.start_server(connected, sock=listener):
                    for case in EXPECTED:
                        before = len(connections)
                        saved = await _deliver(case, port, certificate, rejected)
                        deliveries[case] = saved, len(connections) - before
                    case = None
            finally:
                # SMTP exceptions are deliberately caught by EmailService. Check
                # the independent peer even on cases where delivery should fail.
                results = {}
                for name, tasks in handlers.items():
                    results[name] = await asyncio.gather(*tasks, return_exceptions=True)

            assert None not in handlers, 'Unexpected connection outside SMTP case'
            sessions = accepted = 0
            for name, (saved, audited) in deliveries.items():
                outcomes = results.get(name, [])
                for failure in outcomes:
                    if isinstance(failure, BaseException):
                        ctx.note(f'case={name} stage=handler error={type(failure).__name__}')
                _check_case(name, outcomes, audited)
                outcome = outcomes[0] if outcomes else _Outcome('skipped', 0)
                _check_report(name, saved, outcome.message)
                count = int(outcome.message is not None)
                sessions += len(outcomes)
                accepted += count
                alert = ''
                if name == 'untrusted':
                    assert rejected.is_set()
                    alert = ' alert=TLSV1_ALERT_UNKNOWN_CA'
                ctx.note(f'case={name} stage={outcome.stage} code={outcome.code} '
                         f'connections={len(outcomes)} audited={audited} accepted={count}{alert}')
            assert len(connections) == sessions and accepted == 1
            ctx.note(f'total connections={sessions} audited={len(connections)} accepted={accepted}')


def run(ctx):
    asyncio.run(asyncio.wait_for(_scenario(ctx), timeout=60), loop_factory=asyncio.SelectorEventLoop)
