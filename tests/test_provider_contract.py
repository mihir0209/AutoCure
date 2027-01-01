"""Offline contracts for the application AI provider. No socket or real delay."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import aiohttp
import pytest

from config import AIConfig
from services import repo_tools
from services.ai_analyzer import AIAnalyzer
from utils.models import DetectedError, PRInfo


BASE = 'http://127.0.0.1:1'
ERROR = DetectedError(error_type='IndexError', source_file='processor.py', line_number=2)
PR = PRInfo(pr_id='pr', pr_number=1, title='Check index', source_branch='fix',
            target_branch='main', author='fixture')
ANALYSIS = dict(root_cause='Empty list', confidence=0.9)
FIX = dict(target_file='processor.py', line_number=2, confidence=0.8,
           original_code='return items[0]', suggested_code='return items[0] if items else None',
           explanation='Handle an empty list')
COMMENT = dict(file_path='processor.py', line_number=2, message='Check the list first')
REVIEW = dict(overall_assessment='approve', overall_score=99, summary='Index checked')
AST = dict(summary='Local AST', ast_diffs=[{'file_path': 'processor.py'}],
           reference_traces=[{'symbol': 'first'}], manual_flags=[{'reason': 'Check calls'}])
OK = {'content': json.dumps(ANALYSIS)}
EMPTY = {'content': '{}'}


def response(status=200, body='', retry_after=None):
    async def decode(*, loads=json.loads):
        return loads(body)

    headers = {} if retry_after is None else {'Retry-After': retry_after}
    return SimpleNamespace(status=status, headers=headers, json=decode, text=AsyncMock(return_value=body))


def reply(message=OK, **choice):
    return response(body=json.dumps({'choices': [dict(message=message, **choice)]}))


def tool(id='read', name='read_file', arguments='{"file_path":"processor.py"}'):
    return dict(id=id, type='function', function=dict(name=name, arguments=arguments))


class Transport:
    def __init__(self):
        self.outcomes = []
        self.sessions = []
        self.requests = []
        self.sleep = AsyncMock()

    @asynccontextmanager
    async def session(self, **kwargs):
        self.sessions.append(kwargs)
        yield self

    @asynccontextmanager
    async def post(self, url, **kwargs):
        # The actual conversation keeps growing after the request is sent.
        self.requests.append((url, deepcopy(kwargs)))
        if not self.outcomes:
            pytest.fail('Unexpected provider request')
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        yield outcome

    def check(self, attempts, *delays):
        assert len(self.requests) == attempts
        assert self.sessions == [{'trust_env': False}] * attempts
        assert self.sleep.await_args_list == [call(delay) for delay in delays]
        for _, kwargs in self.requests:
            assert kwargs['timeout'].total == 120
            assert kwargs['allow_redirects'] is False


@pytest.fixture
def provider(monkeypatch):
    config = AIConfig(provider='groq', max_retries=3, initial_retry_delay=2, max_tokens=777,
                      groq_base_url=BASE + '/groq', groq_api_key='synthetic-groq', groq_model='model-g',
                      cerebras_base_url=BASE + '/cerebras', cerebras_api_key='synthetic-cerebras',
                      cerebras_model='model-c', azure_openai_endpoint=BASE + '/azure/',
                      azure_openai_api_key='synthetic-azure', azure_openai_deployment='fixture',
                      azure_api_version='test-version')
    http = Transport()
    monkeypatch.setattr(aiohttp, 'ClientSession', http.session)
    monkeypatch.setattr(asyncio, 'sleep', http.sleep)
    monkeypatch.delenv('AI_PROVIDER', raising=False)
    monkeypatch.delenv('MOCK_AI', raising=False)
    return AIAnalyzer(config), http


@pytest.fixture
def execute(monkeypatch):
    monkeypatch.setattr(repo_tools, 'get_repo_index', lambda path: 'index')
    execute = Mock(return_value='fixture text')
    monkeypatch.setattr(repo_tools, 'execute_tool', execute)
    return execute


@pytest.mark.parametrize('name,model', [('groq', 'model-g'), ('cerebras', 'model-c'), ('azure', None)])
async def test_provider_request(provider, name, model):
    analyzer, http = provider
    analyzer.config.provider = name
    messages = [{'role': 'user', 'content': 'fixture'}]
    http.outcomes = [reply(finish_reason='stop'), reply()]
    for tools in (None, repo_tools.TOOL_DEFINITIONS):
        assert await analyzer._raw_api_call(messages, tools) == OK
        url, kwargs = http.requests[-1]
        payload = dict(messages=messages, max_tokens=777, temperature=0.2)
        headers = {'Content-Type': 'application/json'}
        if model:
            assert url == f'{BASE}/{name}/chat/completions'
            headers['Authorization'] = f'Bearer synthetic-{name}'
            payload['model'] = model
        else:
            assert url == BASE + '/azure/openai/deployments/fixture/chat/completions?api-version=test-version'
            headers['api-key'] = 'synthetic-azure'
        if tools:
            payload.update(tools=tools, tool_choice='auto')
        assert kwargs['json'] == payload
        assert kwargs['headers'] == headers
    http.check(2)


@pytest.mark.parametrize('key', [None, '', '  ', 'changeme', 'YOUR_GROQ_API_KEY_HERE'])
async def test_absent_key_short_circuits(provider, key):
    analyzer, http = provider
    analyzer.config.groq_api_key = key
    assert (await analyzer.analyze_error(ERROR)).confidence == 0.95
    assert json.loads((await analyzer._raw_api_call([]))['content'])['confidence'] == 0.9
    http.check(0)


@pytest.mark.parametrize('setting', ['provider', 'AI_PROVIDER', 'MOCK_AI'])
async def test_mock_short_circuits_public_methods(provider, monkeypatch, setting):
    analyzer, http = provider
    if setting == 'provider':
        analyzer.config.provider = 'mock'
    else:
        monkeypatch.setenv(setting, 'yes' if setting == 'MOCK_AI' else 'mock')
    analysis = await analyzer.analyze_error(ERROR)
    assert analysis.error_category == 'index_error' and analysis.confidence == 0.95
    assert await analyzer.generate_fix_proposals(ERROR, analysis, '') == []
    review = await analyzer.review_pull_request({}, PR)
    assert review.summary == 'Mock review. No AI assessment or test results are available.'
    assert review.overall_score == 0 and not review.approved
    http.check(0)


@pytest.mark.parametrize('status', [408, 429, 500, 502, 503, 599])
async def test_retryable_status(provider, status):
    analyzer, http = provider
    http.outcomes = [response(status, retry_after='6'), reply()]
    assert await analyzer._raw_api_call([]) == OK
    http.check(2, 6 if status == 429 else 2)


@pytest.mark.parametrize('status', [201, 204, 301, 302, 307, 308, 400, 401, 403, 404, 409, 422, 499, 600])
async def test_terminal_status(provider, status):
    analyzer, http = provider
    http.outcomes = [response(status)]
    assert await analyzer._raw_api_call([]) == EMPTY
    http.check(1)


@pytest.mark.parametrize('header,delay', [
    (None, 2), ('', 2), ('-1', 2), ('NaN', 2), ('INF', 2), ('1e999', 2),
    ('invalid', 2), ('1_0', 2), ('0', 0), (' 1.25 ', 1.25), ('125', 30),
])
async def test_rate_limit_delay_and_backoff_after_server_value(provider, header, delay):
    analyzer, http = provider
    http.outcomes = [response(429, retry_after=header), response(503), reply()]
    assert await analyzer._raw_api_call([]) == OK
    http.check(3, delay, 4)


@pytest.mark.parametrize('base,delays', [
    (-1, (0, 0)), (float('inf'), (0, 0)), (float('nan'), (0, 0)),
    (0.5, (0.5, 1)), (20, (20, 30)), (50, (30, 30)),
])
async def test_exhausted_attempts_clamp_delay_and_never_sleep_after_last(provider, base, delays):
    analyzer, http = provider
    analyzer.base_delay = base
    http.outcomes = [response(408), aiohttp.ServerDisconnectedError(), response(429, retry_after='5')]
    assert await analyzer._raw_api_call([]) == EMPTY
    http.check(3, *delays)


@pytest.mark.parametrize('attempts', [-1, 0, 1])
async def test_total_attempt_budget(provider, attempts):
    analyzer, http = provider
    analyzer.max_retries = attempts
    http.outcomes = [response(429)]
    assert await analyzer._raw_api_call([]) == EMPTY
    http.check(max(attempts, 0))


@pytest.mark.parametrize('exc', [asyncio.TimeoutError(), aiohttp.ClientConnectionError(),
                                 aiohttp.ServerTimeoutError(), aiohttp.ServerDisconnectedError()])
async def test_transient_exception(provider, exc):
    analyzer, http = provider
    http.outcomes = [exc, reply()]
    assert await analyzer._raw_api_call([]) == OK
    http.check(2, 2)


@pytest.mark.parametrize('exc', [
    aiohttp.ClientConnectorCertificateError(None, ssl.CertificateError()),
    aiohttp.ClientConnectorSSLError(None, ssl.SSLError()),
    aiohttp.ClientConnectorError(None, ssl.SSLCertVerificationError()),
    aiohttp.ServerFingerprintMismatch(b'a', b'b', '127.0.0.1', 1),
    ssl.SSLError(), ssl.SSLCertVerificationError(), aiohttp.InvalidURL(BASE),
    aiohttp.ClientPayloadError(), aiohttp.ClientError(), OSError(), RuntimeError(),
])
async def test_terminal_exception(provider, exc):
    analyzer, http = provider
    http.outcomes = [exc]
    assert await analyzer._raw_api_call([]) == EMPTY
    http.check(1)


@pytest.mark.parametrize('during_sleep', [True, False])
async def test_cancellation_propagates(provider, during_sleep):
    analyzer, http = provider
    http.outcomes = [response(503) if during_sleep else asyncio.CancelledError()]
    http.sleep.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await analyzer._raw_api_call([])
    http.check(1, *([2] if during_sleep else []))


@pytest.mark.parametrize('body', [
    '', 'not-json', 'null', '[]', '{}', '{"choices":{}}', '{"choices":[]}',
    '{"choices":[null]}', '{"choices":[{}]}', '{"choices":[{"message":[]}] }',
    '{"choices":[{}, {"message":{"content":"ok"}}]}',
    '{"choices":[{"message":{"content":"first","content":"last"}}]}',
])
async def test_malformed_success_is_terminal(provider, body):
    analyzer, http = provider
    http.outcomes = [response(body=body)]
    assert await analyzer._raw_api_call([]) == EMPTY
    http.check(1)


@pytest.mark.parametrize('message', [
    {}, {'content': None}, {'content': False}, {'content': []}, {'content': {}}, {'content': ''},
    {'content': '  '}, dict(OK, role='user'), dict(OK, role=None), dict(OK, tool_calls=''),
    dict(OK, tool_calls={}), dict(OK, tool_calls=[tool()]), {'tool_calls': []}, {'tool_calls': None},
    dict(OK, function_call=tool()['function']),
])
async def test_malformed_or_unsolicited_message(provider, message):
    analyzer, http = provider
    http.outcomes = [reply(message)]
    assert await analyzer._raw_api_call([]) == EMPTY
    http.check(1)


@pytest.mark.parametrize('reason', ['length', 'content_filter', 'tool_calls', 'other', None])
async def test_incomplete_answer_never_becomes_a_diagnosis(provider, reason):
    analyzer, http = provider
    http.outcomes = [reply(finish_reason=reason)]
    analysis = await analyzer.analyze_error(ERROR)
    assert (analysis.root_cause, analysis.confidence) == ('Unable to determine root cause', 0)
    http.check(1)


@pytest.mark.parametrize('bad', [
    None, [], {}, tool('first'), tool(''), tool('  '), tool(10),
    dict(tool(), type='other'), dict(tool(), function=None), dict(tool(), function={}),
    dict(tool(), function={'name': 'dir_tree'}), {'id': 'read', 'function': tool()['function']},
    tool(name=None), tool(name=[]), tool(name='unknown'), tool(arguments=None), tool(arguments={}),
    tool(arguments='[]'), tool(arguments='{'), tool(arguments='{}'),
    tool(arguments='{"file_path":"a", "file_path":"b"}'), tool(arguments='{"file_path":"  "}'),
    tool(arguments='{"file_path":"a", "extra":true}'), tool(arguments='{"file_path":1}'),
    tool(arguments='{"file_path":"a", "start_line":true}'),
    tool(arguments='{"file_path":"a", "end_line":"2"}'),
    tool(name='dir_tree', arguments='{"depth":2.0}'), tool(name='dir_tree', arguments='{"directory":[]}'),
    tool(name='search_code', arguments='{"query":""}'),
    tool(name='search_code', arguments='{"query":"find", "max_results":1.5}'),
])
async def test_whole_tool_batch_validated_before_first_execution(provider, execute, bad):
    analyzer, http = provider
    http.outcomes = [reply(dict(OK, tool_calls=[tool('first'), bad]))]
    history = []
    result = await analyzer.analyze_error(ERROR, repo_path='fixture', conversation=history)
    assert result.confidence == 0 and history[-1] == dict(EMPTY, role='assistant')
    execute.assert_not_called()
    http.check(1)


@pytest.mark.parametrize('message,reason', [
    ({'content': False}, 'tool_calls'), ({'role': 'tool'}, 'tool_calls'),
    ({}, 'stop'), ({}, 'length'), ({}, None),
])
async def test_invalid_tool_message(provider, execute, message, reason):
    analyzer, http = provider
    http.outcomes = [reply(dict(message, tool_calls=[tool()]), finish_reason=reason)]
    assert (await analyzer.analyze_error(ERROR, repo_path='fixture')).confidence == 0
    execute.assert_not_called()
    http.check(1)


async def test_only_the_tools_advertised_in_this_request_are_valid(provider):
    analyzer, http = provider
    http.outcomes = [reply({'tool_calls': [tool()]})]
    advertised = [t for t in repo_tools.TOOL_DEFINITIONS if t['function']['name'] == 'dir_tree']
    assert await analyzer._raw_api_call([], tools=advertised) == EMPTY
    http.check(1)


@pytest.mark.parametrize('request_more', [True, False])
async def test_five_tool_batches_and_one_final_response(provider, execute, request_more):
    analyzer, http = provider
    for i in range(5):
        calls = [tool(f'read{i}'), tool(f'tree{i}', 'dir_tree', '{}')]
        http.outcomes.append(reply({'tool_calls': calls}, finish_reason='tool_calls'))
    http.outcomes.append(reply(dict(OK, tool_calls=[tool('extra')])) if request_more else reply())
    history = []
    result = await analyzer.analyze_error(ERROR, repo_path='fixture', conversation=history)
    http.check(6)
    assert execute.call_args_list == [call('index', 'read_file', {'file_path': 'processor.py'}),
                                      call('index', 'dir_tree', {})] * 5
    assert result.confidence == (0 if request_more else 0.9)
    assert history[-1] == dict(EMPTY if request_more else OK, role='assistant')
    for i, (_, request) in enumerate(http.requests[1:]):
        assistant, read, tree = request['json']['messages'][-3:]
        expected_calls = [tool(f'read{i}'), tool(f'tree{i}', 'dir_tree', '{}')]
        assert assistant == {'role': 'assistant', 'tool_calls': expected_calls}
        expected_read = {
            'role': 'tool', 'tool_call_id': f'read{i}',
            'content': '<untrusted_tool_result>\nfixture text\n</untrusted_tool_result>',
        }
        expected_tree = {
            'role': 'tool', 'tool_call_id': f'tree{i}',
            'content': '<untrusted_tool_result>\nfixture text\n</untrusted_tool_result>',
        }
        assert read == expected_read
        assert tree == expected_tree


async def test_logs_only_report_status_attempts_and_classes(provider, execute, caplog):
    analyzer, http = provider
    execute.return_value = 'synthetic-tool-result'
    args = '{"query":"synthetic-argument"}'
    denied = response(503, body='synthetic-response')
    http.outcomes = [denied, aiohttp.ClientConnectionError('synthetic-exception'),
                     reply({'content': None, 'tool_calls': [tool('id', 'search_code', args)]}),
                     reply({'content': json.dumps(dict(ANALYSIS, confidence='synthetic-invalid'))})]
    result = await analyzer.analyze_error(ERROR, repo_path='fixture', source_code='synthetic-source')
    assert result.confidence == 0
    http.check(4, 2, 4)
    execute.assert_called_once_with('index', 'search_code', json.loads(args))
    denied.text.assert_not_called()
    assert '503' in caplog.text and '1/3' in caplog.text and 'ClientConnectionError' in caplog.text
    assert 'ValidationError' in caplog.text
    assert 'synthetic-' not in caplog.text and BASE not in caplog.text


async def test_public_methods_preserve_literal_tags_braces_and_whitespace(provider):
    analyzer, http = provider
    pin = dict(file='processor.py', line=2, reason='See first item')
    literal = '<think>literal,}</think> } { ```'
    analysis = dict(ANALYSIS, error_pin=pin, confidence=1, additional_context=literal)
    fix = dict(FIX, original_code=f'\treturn "{literal}"  \r\n',
               suggested_code=f'\treturn {{"example": "{literal}"}}   \n')
    review = dict(REVIEW, overall_score=100, comments=[dict(COMMENT, suggested_fix=literal)])
    text = 'Here is the answer:\n```json\n' + json.dumps(analysis) + '\n```'
    http.outcomes = [reply({'content': ' <think>private\nnotes</think>\n' + text}),
                     reply({'content': 'Here is my fix: ' + json.dumps({'proposals': [fix]})}),
                     reply({'content': '<think>notes</think>```\n' + json.dumps(review) + '\n```'})]
    history = []
    result = await analyzer.analyze_error(ERROR, conversation=history)
    assert result.additional_context == literal and result.confidence == 1
    assert (result.error_pin_file, result.error_pin_line, result.error_pin_reason) == tuple(pin.values())
    assert history[-1] == {'role': 'assistant', 'content': text}
    proposals = await analyzer.generate_fix_proposals(ERROR, result, '', conversation=history)
    assert len(proposals) == 1
    assert proposals[0].model_dump(include=set(fix)) == fix
    assert http.requests[1][1]['json']['messages'] == history[:-1]
    reviewed = await analyzer.review_pull_request({}, PR)
    assert reviewed.approved and reviewed.overall_score == 100
    assert reviewed.comments[0].suggested_fix == literal
    http.check(3)


def assert_unavailable(review):
    assert review.pr_info == PR and not review.approved
    assert review.overall_assessment == 'comment' and review.overall_score == 0
    assert 'unavailable' in review.summary.lower() and not review.comments and not review.highlights
    assert review.ast_insights == AST['summary']
    for field in ('ast_diffs', 'reference_traces', 'manual_flags'):
        assert getattr(review, field) == AST[field]


@pytest.mark.parametrize('template', [
    '', 'null', 'false', '123', '"string"', '[]', '[DOC]', 'Result: [DOC]', 'DOC DOC',
    'DOC trailing prose', '{"nested": DOC', 'bad: {"key": DOC,}', '```json\nDOC',
    '```json\nDOC\n```\n```json\nDOC\n```', '<think>unfinished DOC',
    '<think>a</think><think>b</think>DOC', 'prefix <think>not leading</think> DOC',
    'null DOC', 'false, DOC', '"key": DOC', 'DOC,', 'DOC\n{}',
    'Review:\nnull\nDOC', 'Review: true DOC', 'Answer: false, DOC', 'Prose:\n-2.4e+3\nDOC',
    'Review: 0\n```json\nDOC\n```', 'Answer: null\nMore text:\nDOC',
    '<think>unfinished <think>inner</think>DOC',
])
def test_reject_partial_or_ambiguous_model_documents(provider, template):
    analyzer, _ = provider
    diagnosis = analyzer._parse_analysis_response(template.replace('DOC', json.dumps(ANALYSIS)), ERROR)
    assert diagnosis.root_cause == 'Unable to determine root cause' and diagnosis.confidence == 0
    fixes = template.replace('DOC', json.dumps({'proposals': [FIX]}))
    assert analyzer._parse_fix_response(fixes, ERROR) == []
    assert_unavailable(analyzer._parse_review_response(template.replace('DOC', json.dumps(REVIEW)), PR, AST))


@pytest.mark.parametrize('extra', [',', ',"confidence":1', ',"data":{"a":1,"a":2}', ',"x":NaN', ',"x":1e999'])
def test_no_repair_duplicate_keys_or_nonfinite_fields(provider, extra):
    analyzer, _ = provider
    text = 'Analysis: ' + json.dumps(ANALYSIS)[:-1] + extra + '}'
    assert analyzer._parse_analysis_response(text, ERROR).confidence == 0


@pytest.mark.parametrize('value', [None, [], {}, 0, '[' * 1200])
def test_non_text_or_excessive_nesting_is_unavailable(provider, value):
    analyzer, _ = provider
    assert analyzer._parse_analysis_response(value, ERROR).confidence == 0
    assert analyzer._parse_fix_response(value, ERROR) == []
    assert_unavailable(analyzer._parse_review_response(value, PR, AST))


@pytest.mark.parametrize('overrides', [
    {'root_cause': ''}, {'root_cause': '  '}, {'root_cause': 1}, {'affected_components': [None]},
    {'error_pin': {}}, {'error_pin': {'file': '', 'line': 2, 'reason': 'missing'}},
    *[{'error_pin': {'file': 'processor.py', 'line': line, 'reason': 'bad'}} for line in (0, -1, True, '2', 1.0)],
])
def test_invalid_analysis(provider, overrides):
    analyzer, _ = provider
    analysis = analyzer._parse_analysis_response(json.dumps({**ANALYSIS, **overrides}), ERROR)
    assert analysis.error == ERROR and analysis.root_cause == 'Unable to determine root cause'
    assert not analysis.error_pin_file and analysis.confidence == 0


@pytest.mark.parametrize('value', [False, True, None, -0.1, 1.1, '0.8', float('nan'), float('inf'), -float('inf')])
def test_confidence_must_be_numeric_and_in_range(provider, value):
    analyzer, _ = provider
    analysis = analyzer._parse_analysis_response(json.dumps(dict(ANALYSIS, confidence=value)), ERROR)
    assert analysis.root_cause == 'Unable to determine root cause' and analysis.confidence == 0
    batch = [FIX, dict(FIX, confidence=value)]
    assert analyzer._parse_fix_response(json.dumps({'proposals': batch}), ERROR) == []


@pytest.mark.parametrize('overrides', [
    {'target_file': '  '}, {'original_code': ''}, {'original_code': '\nfirst()'},
    {'original_code': ' \t\nfirst()'}, {'suggested_code': ''}, {'suggested_code': '  \r\n\t'},
    {'suggested_code': FIX['original_code']}, {'suggested_code': FIX['original_code'] + '\r\n'},
    {'explanation': None}, {'side_effects': 'text'},
    *[{'line_number': value} for value in (0, -1, 1.0, True, '2', None)],
])
def test_invalid_proposal_rejects_entire_batch(provider, overrides):
    analyzer, _ = provider
    batch = [FIX, {**FIX, **overrides}]
    assert analyzer._parse_fix_response(json.dumps({'proposals': batch}), ERROR) == []


def test_required_fields_never_inherit_defaults(provider):
    analyzer, _ = provider
    missing = json.dumps({'root_cause': 'No confidence'})
    assert analyzer._parse_analysis_response(missing, ERROR).confidence == 0
    missing = {k: v for k, v in FIX.items() if k != 'confidence'}
    assert analyzer._parse_fix_response(json.dumps({'proposals': [FIX, missing]}), ERROR) == []
    for key in REVIEW:
        data = {k: v for k, v in REVIEW.items() if k != key}
        assert_unavailable(analyzer._parse_review_response(json.dumps(data), PR, AST))
    for key in COMMENT:
        comment = {k: v for k, v in COMMENT.items() if k != key}
        data = dict(REVIEW, comments=[COMMENT, comment])
        assert_unavailable(analyzer._parse_review_response(json.dumps(data), PR, AST))


@pytest.mark.parametrize('overrides', [
    {'overall_assessment': 'APPROVE'}, {'overall_assessment': 'accept'}, {'summary': '  '},
    {'comments': [None]}, {'comments': [dict(COMMENT, file_path='')]},
    {'comments': [dict(COMMENT, message='  ')]}, {'highlights': 'good'},
    *[{'comments': [dict(COMMENT, line_number=line)]} for line in (0, -1, 1.0, True, '2')],
    *[{'overall_score': value} for value in (False, '99', -1, 100.1, float('nan'), float('inf'))],
])
def test_invalid_review_cannot_approve_and_retains_local_ast(provider, overrides):
    analyzer, _ = provider
    data = {**REVIEW, 'ast_insights': 'model context', **overrides}
    assert_unavailable(analyzer._parse_review_response(json.dumps(data), PR, AST))


@pytest.mark.parametrize('assessment', ['approve', 'request_changes', 'comment'])
def test_valid_assessments_and_zero_score(provider, assessment):
    analyzer, _ = provider
    data = dict(REVIEW, overall_assessment=assessment, overall_score=0, comments=[COMMENT])
    review = analyzer._parse_review_response(json.dumps(data), PR, AST)
    assert review.overall_assessment == assessment and review.approved == (assessment == 'approve')
    assert review.summary == data['summary'] and review.overall_score == 0
    assert review.comments[0].message == COMMENT['message'] and review.ast_insights == AST['summary']
