"""Exercise review publication entirely within temporary local Git repositories."""
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from services.github_service import GitHubService, _edit_source
from services.repo_tools import get_repo_index
from utils.models import UserRegistration


def git(path, *args):
    return subprocess.run(['git', *args], cwd=path, check=True, capture_output=True, timeout=30).stdout


SOURCE = b'\xef\xbb\xbfdef pick(data):\r\n    return data[0]\r\n'
FIX = dict(target_file='processor.py', line_number=2, original_code='return data[0]',
           suggested_code='return data[0] if data else None')


@pytest.fixture
async def checkout(tmp_path, monkeypatch):
    # A local source and a separate checkout allow the upstream base to advance.
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR', 'GIT_OBJECT_DIRECTORY'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(tmp_path / 'empty-config'))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_ALLOW_PROTOCOL', 'file')
    repo = tmp_path / 'origin'
    repo.mkdir()
    git(repo, 'init', '-b', 'main')
    git(repo, 'config', 'user.name', 'Local Fixture')
    git(repo, 'config', 'user.email', 'fixture@example.org')
    (repo / 'processor.py').write_bytes(SOURCE)
    (repo / 'other.py').write_bytes(b'x = 0\n')
    (repo / 'lib.js').write_bytes(b'const n = 1;\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'base')
    service = GitHubService(tmp_path / 'clones')
    info = await service.clone_repository(UserRegistration(user_id='demo', repo_url=repo.as_uri()))
    assert info
    return service, Path(info.local_path), repo


def snapshot(work):
    return (git(work, 'rev-parse', 'HEAD'), git(work, 'branch', '--show-current'),
            git(work, 'diff', '--cached'), git(work, 'diff'), git(work, 'status', '--porcelain'),
            {p.name: p.read_bytes() for p in work.iterdir() if p.is_file()})


def test_git_leaves_launcher_input_for_the_server(checkout):
    _, work, _ = checkout
    # Give the child a real launcher pipe. hash-object reads until EOF and
    # will consume the server's command if either Git path inherits stdin.
    probe = '''
import sys
from pathlib import Path
from services.ast_review_service import ASTReviewService
from services.github_service import _run_git

args = ['hash-object', '--stdin']
empty = _run_git(*args, data=b'', check=True).stdout.strip()
assert _run_git(*args, check=True).stdout.strip() == empty
assert ASTReviewService._run_git(Path.cwd(), args).strip() == empty.decode()
assert _run_git(*args, data=b'source', check=True).stdout.strip() != empty
assert sys.stdin.buffer.read() == b'stop'
'''
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
    subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', probe], cwd=work, env=env,
                   input=b'stop', check=True, timeout=30)


def test_batch_preserves_encoding_line_endings_and_original_offsets():
    source = SOURCE + b'def again(data):\r\n    return data[0]'
    with pytest.raises(ValueError):
        _edit_source(source, [dict(FIX, line_number=None)])
    changed = _edit_source(source, [dict(FIX, suggested_code='value = data[0]\nreturn value'),
                                    dict(FIX, line_number=4)])
    assert changed == (b'\xef\xbb\xbfdef pick(data):\r\n    value = data[0]\r\n    return value\r\n'
                       b'def again(data):\r\n    return data[0] if data else None')


@pytest.mark.parametrize('invalid', [
    dict(FIX, line_number=1), dict(FIX, line_number=True), dict(FIX, original_code='data[0]'),
    dict(FIX, suggested_code=FIX['original_code']), dict(FIX, suggested_code='return ('),
    dict(FIX, target_file='../processor.py'), dict(FIX, target_file='missing.py'),
    dict(target_file='lib.js', original_code='const n = 1;', suggested_code='const n = ;'),
])
def test_review_rejects_invalid_edits(checkout, invalid):
    service, work, _ = checkout
    with pytest.raises((ValueError, SyntaxError)):
        service._review_commit(str(work), 'HEAD', [invalid], 'reject')
    assert git(work, 'status', '--porcelain') == b''


async def test_new_branch_on_latest_base_preserves_checkout_and_index(checkout):
    service, work, origin = checkout
    (origin / 'other.py').write_bytes(b'x = 1\n')
    git(origin, 'commit', '-am', 'advance upstream')
    (work / 'processor.py').write_bytes(b'# local stage\n')
    git(work, 'add', 'processor.py')
    (work / 'processor.py').write_bytes(b'# independent work\n')
    (work / 'notes').write_bytes(b'untracked')
    before = snapshot(work)
    assert not await service.pull_repository('demo')
    sha = await service.publish_fixes('demo', 'main', 'review/one', [FIX], 'review', '')
    assert sha and git(origin, 'rev-parse', 'review/one').decode().strip() == sha
    assert git(origin, 'rev-parse', sha + '^') == git(origin, 'rev-parse', 'main')
    assert git(origin, 'show', sha + ':processor.py') == SOURCE.replace(b'data[0]', b'data[0] if data else None')
    assert git(origin, 'show', sha + ':other.py') == b'x = 1\n'
    assert git(origin, 'diff', '--name-only', 'main', sha) == b'processor.py\n'
    assert not await service.publish_fixes('demo', 'main', 'review/one', [FIX], 'second commit', '')
    assert git(origin, 'rev-parse', 'review/one').decode().strip() == sha
    assert snapshot(work) == before


async def test_existing_identical_review_ref_is_not_a_new_publication(checkout, monkeypatch):
    service, _, origin = checkout
    # Identical tree, message and timestamp produce the very same commit ID.
    for field in ('GIT_AUTHOR_DATE', 'GIT_COMMITTER_DATE'):
        monkeypatch.setenv(field, '2026-01-01T00:00:00+00:00')
    request = ('demo', 'main', 'review/repeat', [FIX], 'repeat', '')
    first = await service.publish_fixes(*request)
    assert first
    assert await service.publish_fixes(*request) is None
    assert git(origin, 'rev-parse', 'review/repeat').decode().strip() == first


async def test_no_partial_publication_on_failure(checkout):
    service, work, origin = checkout
    before = snapshot(work)
    stale = dict(target_file='other.py', original_code='x = 999', suggested_code='x = 1')
    for batch in ([FIX, stale], [FIX, FIX], []):
        assert not await service.publish_fixes('demo', 'main', 'review/all', batch, 'batch', '')
    assert not await service.publish_fixes('demo', 'main', 'main', [FIX], 'base', '')
    assert git(origin, 'for-each-ref', '--format=%(refname)', 'refs/heads') == b'refs/heads/main\n'
    assert snapshot(work) == before


async def test_clean_sync_fast_forwards_and_preserves_other_branches(checkout):
    service, work, origin = checkout
    index = get_repo_index(str(work))
    assert index.search('x = 0')
    (origin / 'other.py').write_bytes(b'x = 2\n')
    git(origin, 'commit', '-am', 'next')
    assert await service.pull_repository('demo')
    assert index.search('x = 2') and not index.search('x = 0')
    assert git(work, 'rev-parse', 'HEAD') == git(origin, 'rev-parse', 'HEAD')
    assert service.repos['demo'].latest_commit == git(work, 'rev-parse', 'HEAD').decode().strip()
    git(work, 'checkout', '-b', 'user-work')
    assert not await service.pull_repository('demo')
    assert git(work, 'branch', '--show-current') == b'user-work\n'


async def test_restart_only_attaches_the_registered_branch(checkout):
    service, work, origin = checkout
    registration = UserRegistration(user_id='demo', repo_url=origin.as_uri(), base_branch='main')
    git(work, 'checkout', '-b', 'independent-work')
    (work / 'other.py').write_bytes(b'x = 42\n')
    before = snapshot(work)
    restarted = GitHubService(service.repos_base_path)
    assert await restarted.clone_repository(registration) is None
    assert 'demo' not in restarted.repos
    assert snapshot(work) == before

    git(work, 'checkout', '--detach')
    assert await restarted.clone_repository(registration) is None
    assert await restarted.clone_repository(registration.model_copy(update={'base_branch': ''})) is None
    git(work, 'checkout', 'main')
    restored = await restarted.clone_repository(registration)
    assert restored and restored.current_branch == 'main'
    assert (work / 'other.py').read_bytes() == b'x = 42\n'


@pytest.mark.parametrize('push_only', [False, True])
@pytest.mark.parametrize('additional', [False, True])
async def test_changed_remote_cannot_redirect_publication(checkout, push_only, additional):
    service, work, origin = checkout
    other = origin.with_name('other')
    git(origin, 'clone', '--', origin.as_uri(), str(other))
    option = ['--push'] if push_only else []
    if additional:
        if push_only:
            git(work, 'remote', 'set-url', '--push', 'origin', origin.as_uri())
        option.append('--add')
    git(work, 'remote', 'set-url', *option, 'origin', other.as_uri())
    if not push_only:
        assert not await service.pull_repository('demo')
    result = await service.publish_fixes('demo', 'main', 'review/one', [FIX], 'review', '')
    for remote in (other, origin):
        assert git(remote, 'branch', '--format=%(refname:short)') == b'main\n'
    assert result is None


async def test_late_clone_cannot_replace_a_new_registration(checkout, offline_server, monkeypatch):
    main, _, _ = offline_server
    service, work, origin = checkout
    replacement = origin.with_name('replacement')
    git(origin, 'clone', '--', origin.as_uri(), str(replacement))
    started, release = asyncio.Event(), asyncio.Event()
    inspect = service.get_repo_info

    async def delay_first(user_id, path):
        if path == work:
            started.set()
            await asyncio.wait_for(release.wait(), timeout=15)
        return await inspect(user_id, path)

    monkeypatch.setattr(main, 'get_github_service', lambda: service)
    monkeypatch.setattr(service, 'get_repo_info', delay_first)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_WAIT_SECONDS', 0.05)
    monkeypatch.setattr(main, 'CHECKOUT_LOCK_POLL_SECONDS', 0.01)
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_DEFER_SECONDS', 0.01)
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_RETRY_DELAYS', (0.01, 0.01, 0.01))
    async with main.app.router.lifespan_context(main.app), AsyncClient(
        transport=ASGITransport(app=main.app), base_url='http://testserver'
    ) as http:
        url = '/api/v1/register'
        first = asyncio.create_task(http.post(url, json=dict(user_id='demo', repo_url=origin.as_uri())))
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            assert (await http.delete('/api/v1/user/demo')).is_success
            assert (await http.post(url, json=dict(user_id='demo', repo_url=replacement.as_uri()))).is_success
        finally:
            release.set()
            assert (await first).is_success
        deadline = time.monotonic() + 5
        ready = {}
        while time.monotonic() < deadline:
            ready = (await http.get('/api/v1/repo/demo/status')).json()
            if ready.get('status') == 'ready' and Path(ready['local_path']) != work:
                break
            await asyncio.sleep(0.01)
        assert ready['status'] == 'ready' and Path(ready['local_path']) != work
        assert service.repos['demo'].repo_url == replacement.as_uri()
        assert service.repos['demo'].local_path == ready['local_path']
        assert (await http.delete('/api/v1/user/demo')).is_success
        assert 'demo' not in service.repos


def stream_proposal(http):
    with http.websocket_connect('/ws/logs/demo') as ws:
        ws.send_json(dict(level='ERROR', message='IndexError: list index out of range',
                          stack_trace='  File "processor.py", line 2, in pick\nIndexError: list index out of range'))
        assert ws.receive_json()['type'] == 'error_received'
        event = ws.receive_json()
        assert event['type'] == 'analysis_complete' and event['payload']['fix_proposals_count'] == 1
        return event['payload']['report_id']


def test_stored_proposal_stays_with_the_original_repository_and_base(checkout, offline_server, monkeypatch):
    main, _, _ = offline_server
    service, work, origin = checkout
    monkeypatch.setattr(main, 'get_github_service', lambda: service)
    other = origin.with_name('replacement')
    git(origin, 'clone', '--', origin.as_uri(), str(other))
    reg = dict(user_id='demo', repo_url=origin.as_uri(), repo_token='offline-placeholder')
    with TestClient(main.app) as http:
        assert http.post('/api/v1/register', json=reg).is_success
        rid = stream_proposal(http)
        assert http.delete('/api/v1/user/demo').is_success
        assert 'no longer registered' in http.get(f'/api/v1/reports/{rid}').json()['publication_blocker']
    with TestClient(main.app) as http:
        assert http.post('/api/v1/register', json=dict(reg, repo_url=other.as_uri())).is_success
        assert http.get('/api/v1/repo/demo/status').json()['status'] == 'ready'
        response = http.post('/api/v1/fix/apply/demo', json={'report_id': rid})
        assert git(other, 'branch', '--format=%(refname:short)') == b'main\n'
        assert response.status_code == 409
        assert 'repository or base branch changed' in response.json()['detail']
        assert response.json()['detail'] == http.get(f'/api/v1/reports/{rid}').json()['publication_blocker']
        assert http.delete('/api/v1/user/demo').is_success

        git(origin, 'branch', 'release')
        git(work, 'checkout', '-b', 'release')
        assert http.post('/api/v1/register', json=dict(reg, base_branch='release')).is_success
        assert http.get('/api/v1/repo/demo/status').json()['status'] == 'ready'
        assert http.post('/api/v1/fix/apply/demo', json={'report_id': rid}).status_code == 409
        assert http.get(f'/api/v1/reports/{rid}').json()['fix_status'] == 'pending'
        assert http.delete('/api/v1/user/demo').is_success


def test_streamed_error_to_explicit_local_review_branch(checkout, offline_server, monkeypatch):
    main, _, _ = offline_server
    service, work, origin = checkout
    monkeypatch.setattr(main, 'get_github_service', lambda: service)
    initial = git(origin, 'rev-parse', 'main')
    original = snapshot(work)
    with TestClient(main.app) as http:
        reg = dict(user_id='demo', repo_url=origin.as_uri(), repo_token='offline-placeholder')
        assert http.post('/api/v1/register', json=reg).is_success
        assert http.get('/api/v1/repo/demo/status').json()['status'] == 'ready'
        rid = stream_proposal(http)
        url = f'/api/v1/reports/{rid}'
        report = http.get(url).json()
        assert report['fix_status'] == 'pending'
        proposal, = report['proposals']
        assert proposal['target_file'] == 'processor.py' and proposal['line_number'] == 2
        assert git(origin, 'branch', '--format=%(refname:short)') == b'main\n'
        assert snapshot(work) == original

        queued = http.post('/api/v1/fix/apply/demo', json={'report_id': rid}).json()
        assert queued['status'] == 'queued'
        updated = http.get(url).json()
        branch = queued['branch_name']
        assert (updated['fix_status'], updated['branch_name']) == ('pushed', branch)
        assert updated['branch_url'] == updated['compare_url'] == ''
        assert git(origin, 'rev-parse', branch + '^') == git(origin, 'rev-parse', 'main') == initial
        expected = SOURCE.replace(b'return data[0]', proposal['suggested_code'].encode())
        assert expected != SOURCE and git(origin, 'show', branch + ':processor.py') == expected
        assert snapshot(work) == original
        assert http.delete('/api/v1/user/demo').is_success
