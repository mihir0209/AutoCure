"""Exercise review publication entirely within temporary local Git repositories."""
import subprocess
from pathlib import Path

import pytest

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
