"""Check the evidence behind proposal selection, persisted HTML and notifications."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import pytest

from config import EmailConfig
from conftest import serve_app
from database.report_store import get_report_store
from services.confidence_validator import ConfidenceValidator
from services.email_service import EmailService, ReportGenerator
from services.error_replicator import ErrorReplicator
from utils.models import DetectedError, EdgeTestCase, FixProposal, LogEntry, RootCauseAnalysis


@pytest.mark.parametrize('score,met', [(0.749, False), (0.75, True), (0.95, True)])
async def test_no_replay_or_proposal_in_reports_and_mail(offline_server, monkeypatch, score, met):
    monkeypatch.setenv('PUBLIC_URL', 'https://reports.example.org/')
    error = DetectedError(error_type='ValueError', message='wrong name', api_endpoint='/create')
    analysis = RootCauseAnalysis(error=error, root_cause='Invalid name', confidence=score)
    validator = ConfidenceValidator()
    with patch.object(ErrorReplicator, 'replicate_error') as replay:
        result = await validator.validate_error(error, analysis)
        replay.assert_not_called()
    assert result.confidence_met is met
    summary = validator.get_summary_for_email(result)
    assert summary['total_iterations'] == summary['matching_iterations'] == 0
    mail = EmailService(EmailConfig(enable_notifications=True))
    with patch.object(mail, '_send_email', return_value=True) as send:
        saved = await mail.send_analysis_email('dev@example.org', analysis, [], validation_result=result)
    assert saved['report_url'] == f"https://reports.example.org/api/v1/reports/{saved['report_id']}/view"
    assert get_report_store().get(saved['report_id']).confidence == pytest.approx(score)
    html = Path(saved['report_path']).read_text(encoding='utf-8')
    email = send.await_args.kwargs['html_content']
    for text in (html, email):
        assert 'Replay skipped' in text and '1/1' not in text
        assert 'confirmed the root cause' not in text and 'Fix Proposals Ready' not in text
        assert 'iterations were inconsistent' not in text
        if met:
            assert 'No fix proposal was generated' in text
        else:
            assert 'Invalid name' in text


async def test_mixed_http_replays_only_analyze_the_same_failure():
    service = FastAPI()
    received = []

    @service.post('/items')
    async def items(request: Request):
        assert request.headers['autocure-try'] == 'true'
        payload = await request.json()
        received.append(payload)
        responses = [(500, 'IndexError: bad index'), (200, 'IndexError: bad index'),
                     (422, 'IndexError: bad index'), (500, 'IndexError: another failure'),
                     (500, 'Internal Server Error')]
        status, detail = responses[len(received) - 1]
        return JSONResponse({'detail': detail}, status_code=status)

    error = DetectedError(error_type='IndexError', message='Request failed', stack_trace='IndexError: bad index',
                          original_payload={'name': 'item', 'items': [1]}, http_method='POST',
                          api_endpoint='/items', raw_log=LogEntry(response_status=500))
    initial = RootCauseAnalysis(error=error, root_cause='Missing item', confidence=0.95)
    analyzer = Mock(analyze_error=AsyncMock(return_value=initial))
    with serve_app(service) as url:
        result = await ConfidenceValidator(analyzer).validate_error(error, initial, url)
    assert len(received) == 5 and all(p['autocure-try'] for p in received)
    assert 'autocure-try' not in error.original_payload
    analyzer.analyze_error.assert_awaited_once()
    replayed = analyzer.analyze_error.await_args.kwargs['error']
    assert replayed.is_autocure_try and replayed.original_payload == received[0]
    assert result.replication_summary.same_error_count == 1
    assert result.replication_summary.different_error_count == 3
    assert result.replication_summary.no_error_count == 1
    assert result.confidence_score == pytest.approx(50) and not result.confidence_met
    assert '1/5 replays matched' in ReportGenerator.generate(initial, validation_result=result)
    assert '1/5 replays matched' in EmailService()._email_validation_section(result)


async def test_distinct_get_replays_and_disagreement():
    service = FastAPI()
    seen = []

    @service.get('/item')
    async def item(request: Request):
        seen.append(dict(request.query_params))
        return JSONResponse({'error_type': 'ValueError', 'message': 'bad name'}, status_code=400)

    error = DetectedError(error_type='ValueError', message='bad name', api_endpoint='/item')
    initial = RootCauseAnalysis(error=error, root_cause='Item name is valid', confidence=0.9)
    analyzer = Mock(analyze_error=AsyncMock(side_effect=[initial, RootCauseAnalysis(root_cause='Item name is invalid')]))
    with serve_app(service) as url:
        result = await ConfidenceValidator(analyzer).validate_error(error, initial, url)
    assert len(seen) == 2 and seen[0] != seen[1] and seen[0]['autocure-try'] == 'true'
    assert result.replication_summary.reproduction_rate == 1
    assert result.matching_iterations == 1 and not result.confidence_met
    assert result.divergent_findings == ['Item name is invalid']


@pytest.mark.parametrize('failure,field', [(asyncio.TimeoutError, 'timeout_count'),
                                            (aiohttp.ClientConnectionError, 'failed_count')])
async def test_transport_failures_cannot_confirm_a_diagnosis(failure, field):
    error = DetectedError(error_type='ValueError', message='bad name', api_endpoint='/item')
    initial = RootCauseAnalysis(error=error, confidence=0.99)
    analyzer = Mock(analyze_error=AsyncMock())
    with patch.object(aiohttp.ClientSession, 'request', side_effect=failure):
        result = await ConfidenceValidator(analyzer).validate_error(error, initial, 'http://127.0.0.1')
    assert getattr(result.replication_summary, field) == result.total_iterations > 0
    assert not result.replication_summary.is_reproducible and not result.confidence_met
    analyzer.analyze_error.assert_not_awaited()
    error.api_endpoint = 'invalid'
    result = await ConfidenceValidator(analyzer).validate_error(error, initial, 'http://127.0.0.1')
    assert result.total_iterations == 0 and 'Replay failed' in result.evidence and not result.confidence_met


def test_suggested_test_cases_do_not_claim_execution():
    proposal = FixProposal(test_cases=[EdgeTestCase(test_name='empty input')])
    for html in (ReportGenerator._proposals_section([proposal]), EmailService()._email_proposals_section([proposal])):
        assert 'empty input' in html and 'Suggested test (not run)' in html
        assert 'Fixed: PASS' not in html and 'Original: FAIL' not in html
