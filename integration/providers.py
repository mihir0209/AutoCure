"""Exercise the application's AI client against one disposable HTTP peer."""

import asyncio
from collections import deque
from contextlib import contextmanager
import json
import os
import socket
from unittest.mock import patch

import aiohttp
from aiohttp import web

from integration.peers import restrict_to
from integration.support import Context, make_origin


HOST = '127.0.0.1'
PATHS = {
    'groq': '/openai/v1/chat/completions',
    'cerebras': '/v1/chat/completions',
    'azure': '/openai/deployments/catalog/chat/completions?api-version=2024-10-21',
}
ANALYSIS = {
    'root_cause': 'pick indexes an empty list.', 'error_category': 'index_error',
    'severity': 'high', 'affected_components': ['processor.pick'], 'confidence': 0.94,
    'additional_context': 'No first item exists.',
}
PIN = {'file': 'processor.py', 'line': 2, 'reason': 'Unguarded index access.'}
FIX = {
    'target_file': 'processor.py', 'line_number': 2, 'original_code': 'return data[0]',
    'suggested_code': 'return data[0] if data else None', 'confidence': 0.91,
    'explanation': 'Guard the empty case.', 'risk_level': 'low',
    'side_effects': ['Callers must handle None.'],
}
REVIEW = {
    'overall_assessment': 'request_changes', 'overall_score': 64, 'summary': 'Guard empty input.',
    'highlights': ['Small function.'], 'ast_insights': 'pick contains one return statement.',
    'comments': [{'file_path': 'processor.py', 'line_number': 2, 'comment_type': 'bug',
                  'severity': 'warning', 'message': 'An empty list raises IndexError.',
                  'suggested_fix': 'Check the list before indexing.'}],
}


def _analyzer(provider, base):
    from config import AIConfig
    from services.ai_analyzer import AIAnalyzer

    return AIAnalyzer(AIConfig(
        provider=provider, max_retries=3, initial_retry_delay=0, max_tokens=2048,
        groq_base_url=f'{base}/openai/v1', groq_api_key='fixture-groq', groq_model='groq-model',
        cerebras_base_url=f'{base}/v1', cerebras_api_key='fixture-cerebras', cerebras_model='cerebras-model',
        azure_openai_endpoint=f'{base}/', azure_openai_deployment='catalog',
        azure_openai_api_key='fixture-azure', azure_api_version='2024-10-21',
    ))


def _body(provider, messages, *, tools=False):
    body = {'messages': messages, 'temperature': 0.2, 'max_tokens': 2048}
    if provider != 'azure':
        body['model'] = f'{provider}-model'
    if tools:
        from services.repo_tools import TOOL_DEFINITIONS
        body.update(tools=TOOL_DEFINITIONS, tool_choice='auto')
    return body


def _answer(data):
    return {'role': 'assistant', 'content': json.dumps(data)}


def _success(message):
    reason = 'tool_calls' if 'tool_calls' in message else 'stop'
    return web.json_response({'choices': [{'message': message, 'finish_reason': reason}]})


def _check_peer(errors):
    if errors:
        raise AssertionError('Local provider exchange failed') from None


@contextmanager
def _local_clients():
    # Observe the real session constructor. Numeric URLs never need a resolver.
    with (patch.object(aiohttp, 'ClientSession', wraps=aiohttp.ClientSession) as sessions,
          patch.object(aiohttp.DefaultResolver, 'resolve', side_effect=AssertionError) as resolve):
        yield
        assert not resolve.called
        assert sessions.called and all(call.kwargs.get('trust_env') is False
                                       for call in sessions.call_args_list)


class _Peer:
    """Only the requests scripted for the current analyzer call are permitted."""

    def __init__(self, connections):
        self.connections = connections
        self.pending = deque()
        self.observed = []
        self.errors = []

    @contextmanager
    def expect(self, provider, *steps):
        start = len(self.observed)
        self.pending.extend((provider, body, response) for body, response in steps)
        try:
            yield
        finally:
            expected = [(provider, response.status) for _, response in steps]
            if (self.pending or self.observed[start:] != expected
                    or len(self.observed) != len(self.connections)):
                self.errors.append('incomplete exchange')
            _check_peer(self.errors)

    async def handle(self, request):
        try:
            provider, body, response = self.pending.popleft()
            assert request.method == 'POST' and request.raw_path == PATHS[provider]
            assert request.headers.getall('Content-Type', []) == ['application/json']
            azure = provider == 'azure'
            bearer = [] if azure else [f'Bearer fixture-{provider}']
            assert request.headers.getall('Authorization', []) == bearer
            assert request.headers.getall('api-key', []) == (['fixture-azure'] if azure else [])
            assert await request.json() == body
            self.observed.append((provider, response.status))
            return response
        except asyncio.CancelledError:
            self.errors.append('cancelled handler')
            raise
        except Exception:
            # The analyzer may legitimately accept a failed request as unavailable.
            self.errors.append('unexpected request or handler failure')
            return web.Response(status=400)


def _check_analysis(result, error):
    assert result.error == error and result.model_dump(include=set(ANALYSIS)) == ANALYSIS
    assert (result.error_pin_file, result.error_pin_line, result.error_pin_reason) == (
        PIN['file'], PIN['line'], PIN['reason'])


async def _workflow(peer, provider, analyzer, error, source, code, messages):
    from utils.models import CodeReviewResult, PRInfo

    read = {'role': 'assistant', 'content': None, 'tool_calls': [{
        'id': 'read-processor', 'type': 'function',
        'function': {'name': 'read_file', 'arguments': json.dumps({'file_path': 'processor.py'})},
    }]}
    numbered = '\n'.join(f'{n:>4} | {line}' for n, line in enumerate(code.splitlines(), 1))
    tool_result = f'<untrusted_tool_result>\n{numbered}\n</untrusted_tool_result>'
    history = messages + [read, {'role': 'tool', 'tool_call_id': 'read-processor', 'content': tool_result}]
    answer = _answer({**ANALYSIS, 'error_pin': PIN})
    conversation = []
    with peer.expect(provider, (_body(provider, messages, tools=True), _success(read)),
                     (_body(provider, history, tools=True), _success(answer))):
        analysis = await analyzer.analyze_error(error, code, repo_path=str(source), conversation=conversation)
    _check_analysis(analysis, error)
    assert conversation == history + [answer]

    followup = analyzer._build_fix_followup(error)
    assert 'processor.py:2' in followup
    history += [answer, {'role': 'user', 'content': followup}]
    fix = _answer({'proposals': [FIX]})
    with peer.expect(provider, (_body(provider, history, tools=True), _success(fix))):
        proposals = await analyzer.generate_fix_proposals(
            error, analysis, code, repo_path=str(source), conversation=conversation)
    assert conversation == history + [fix]
    proposal, = proposals
    assert proposal.proposal_id and not proposal.test_cases
    assert proposal.model_dump(include=set(FIX)) == FIX

    pr = PRInfo(pr_id='catalog-1', pr_number=1, title='Add pick', author='fixture',
                source_branch='catalog', target_branch='main')
    diff = {'files': [{'filename': 'processor.py', 'additions': 2, 'deletions': 0}],
            'diff': '@@ -0,0 +1,2 @@\n+def pick(data):\n+    return data[0]\n'}
    prompt = analyzer._build_review_prompt(diff, pr)
    assert diff['diff'] in prompt and pr.title in prompt
    review_messages = [{'role': 'system', 'content': analyzer._get_review_system_prompt()},
                       {'role': 'user', 'content': prompt}]
    with peer.expect(provider, (_body(provider, review_messages), _success(_answer(REVIEW)))):
        review = await analyzer.review_pull_request(diff, pr)
    assert review == CodeReviewResult(pr_info=pr, approved=False, reviewed_at=review.reviewed_at, **REVIEW)


async def _faults(peer, provider, analyzer, error, code, messages):
    body = _body(provider, messages)
    with peer.expect(provider,
                     (body, web.Response(status=429, headers={'Retry-After': '0'})),
                     (body, web.Response(status=503)),
                     (body, _success(_answer({**ANALYSIS, 'error_pin': PIN})))):
        recovered = await analyzer.analyze_error(error, code)
    _check_analysis(recovered, error)

    for responses in (
        [web.Response(status=503) for _ in range(3)],
        [web.Response(status=401)],
        [web.Response(status=307, headers={'Location': '/must-not-follow'})],
        [web.Response(text='{"choices":[', content_type='application/json')],
    ):
        with peer.expect(provider, *((body, response) for response in responses)):
            result = await analyzer.analyze_error(error, code)
        assert result.root_cause == 'Unable to determine root cause' and result.confidence == 0


def _snapshot(source, origin):
    # Both repositories are tiny: include the worktree, index, refs and Git objects.
    return {p: (p.stat().st_mode, p.read_bytes()) for root in (source, origin)
            for p in root.rglob('*') if p.is_file()}


async def _exercise(ctx, peer, port, source, origin):
    from utils.models import DetectedError

    before = _snapshot(source, origin)
    code = (source / 'processor.py').read_text(encoding='utf-8')
    error = DetectedError(error_type='IndexError', message='list index out of range', language='python',
                          source_file='processor.py', line_number=2, function_name='pick')
    analyzers = {name: _analyzer(name, f'http://{HOST}:{port}') for name in PATHS}
    assert os.environ['AI_PROVIDER'] == 'mock'
    del os.environ['AI_PROVIDER']
    try:
        for provider, analyzer in analyzers.items():
            start = len(peer.observed)
            prompt = analyzer._build_analysis_prompt(error, code, None, None)
            assert 'IndexError' in prompt and 'processor.py:2' in prompt and code in prompt
            messages = [{'role': 'system', 'content': analyzer._get_system_prompt()},
                        {'role': 'user', 'content': prompt}]
            await _workflow(peer, provider, analyzer, error, source, code, messages)
            await _faults(peer, provider, analyzer, error, code, messages)
            assert _snapshot(source, origin) == before
            ctx.note(f'{provider}: requests={len(peer.observed) - start}; read_file, analysis, fix, '
                     'review=request_changes, 429/503/200 recovered, 503 exhausted, 401 rejected, '
                     '307 not followed, malformed 200 rejected; Git unchanged')
    finally:
        os.environ['AI_PROVIDER'] = 'mock'

    start = len(peer.observed)
    with peer.expect('mock'):
        mock = await analyzers['groq'].analyze_error(error, code)
    assert mock.root_cause.startswith('Mock analysis of IndexError') and mock.confidence == 0.95
    assert _snapshot(source, origin) == before
    ctx.note(f'mock: requests={len(peer.observed) - start}')


async def _scenario(ctx):
    async with asyncio.timeout(60):
        source, origin = await asyncio.to_thread(make_origin, ctx)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((HOST, 0))
            port = sock.getsockname()[1]
            with restrict_to(port) as connections:
                peer = _Peer(connections)
                server = web.Server(peer.handle, access_log=None)
                runner = web.ServerRunner(server, shutdown_timeout=5)
                await runner.setup()
                try:
                    await web.SockSite(runner, sock).start()
                    with _local_clients():
                        await _exercise(ctx, peer, port, source, origin)
                finally:
                    # Stops the socket site and joins active request handlers before checking them.
                    await runner.cleanup()
                    _check_peer(peer.errors)
                assert len(connections) == server.requests_count == len(peer.observed)
                ctx.note(f'HTTP requests={server.requests_count}, audited connections={len(connections)}')


def run(ctx: Context) -> None:
    asyncio.run(_scenario(ctx), loop_factory=asyncio.SelectorEventLoop)
