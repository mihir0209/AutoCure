"""H6 durable publication outbox, recovery worker and replay contracts."""

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from database import job_store as job_store_module
from database.job_store import JobRecord, JobStore, PgJobStore, reset_job_store_for_tests
from services.github_service import PublicationCheckpointError
from utils.models import RepositoryInfo


REG = dict(user_id='durable', repo_url='https://github.com/example/durable',
           repo_token='offline-placeholder', created_at='2026-01-01T10:00:00+00:00',
           base_branch='main')


class FakeLockRedis:
    def __init__(self, *, set_error=None):
        self.locks = {}
        self.ttls = {}
        self.calls = []
        self.set_error = set_error

    async def set(self, key, value, nx=False, ex=None):
        self.calls.append(('set', key, value, nx, ex))
        if self.set_error:
            raise self.set_error
        if nx and key in self.locks:
            return False
        self.locks[key] = value
        self.ttls[key] = int(ex) if ex is not None else None
        return True

    async def eval(self, script, numkeys, key, owner, *args):
        self.calls.append(('eval', script, key, owner, args))
        if self.locks.get(key) != owner:
            return 0
        if 'expire' in script:
            self.ttls[key] = int(args[0])
            return 1
        if 'del' in script:
            self.locks.pop(key, None)
            self.ttls.pop(key, None)
            return 1
        return 0

    async def exists(self, key):
        self.calls.append(('exists', key))
        return 1 if key in self.locks else 0


def _save_report(main, tmp_path, user_id, proposals=None):
    from database.report_store import save_html_report
    target = main._publication_target(main.user_registrations[user_id])
    proposals = proposals or [dict(
        target_file='processor.py', original_code='return items[index]',
        suggested_code='return None')]
    return save_html_report(
        tmp_path / f'{user_id}-{time.time_ns()}.html', 'review', user_id=user_id,
        proposals_count=len(proposals), publication_target=target,
        proposals_json=json.dumps(proposals))


def _payload(main, user_id, report_id, *, branch='review/durable', fixes=None):
    registration = main.user_registrations[user_id]
    if fixes is None:
        fixes = [dict(target_file='processor.py', original_code='return items[index]',
                      suggested_code='return None')]
    return main._publication_payload(
        report_id, user_id, registration, fixes, branch, 'AutoCure: test publication')


# ---------------------------------------------------------------------------
# Job store


def test_sqlite_job_store_lifecycle_bounds_orphans_and_filters(tmp_path):
    clock = [1000.0]
    store = JobStore(tmp_path / 'jobs.db', now=lambda: clock[0])
    job = store.enqueue('publish_review', {'a': 1}, subject_id='r1', scope_key='u1',
                        idempotency_key='key-1')
    assert job.status == 'pending' and job.attempts == 0 and job.max_attempts == 3
    duplicate = store.enqueue('publish_review', {'a': 2}, subject_id='r1', scope_key='u1',
                              idempotency_key='key-1')
    assert duplicate.job_id == job.job_id and duplicate.payload == {'a': 1}
    assert store.active_publication('r1').job_id == job.job_id
    clock[0] += 86401.0
    assert store.active_publication('r1', max_age_seconds=86400) is None
    clock[0] = 1000.0

    for bad_kwargs in (
        dict(kind='', payload={}),
        dict(kind='publish_review', payload=[]),
        dict(kind='publish_review', payload={'x': object()}),
        dict(kind='publish_review', payload={}, max_attempts=0),
        dict(kind='publish_review', payload={}, max_attempts=11),
        dict(kind='publish_review', payload={}, idempotency_key=''),
    ):
        with pytest.raises(ValueError):
            store.enqueue(**bad_kwargs)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(job_store_module, 'get_config',
                        lambda: SimpleNamespace(max_request_bytes=64))
    try:
        with pytest.raises(ValueError, match='Job payload exceeds limits'):
            store.enqueue('publish_review', {'blob': 'x' * 100})
    finally:
        monkeypatch.undo()

    # Filters: kind/scope/available_at.
    assert store.claim_next('o0', 120, kinds=('other',), scope_keys={'u1'}) is None
    assert store.claim_next('o0', 120, kinds=('publish_review',), scope_keys=set()) is None
    assert store.claim_next('o0', 120, kinds=('publish_review',), scope_keys={'other'}) is None
    claimed = store.claim_next('owner-1', 120, kinds=('publish_review',),
                               scope_keys={'u1'})
    assert claimed.job_id == job.job_id and claimed.status == 'running'
    assert claimed.attempts == 1 and claimed.lease_owner == 'owner-1'
    assert store.claim_next('owner-2', 120, kinds=('publish_review',),
                            scope_keys={'u1'}) is None

    assert store.owns_lease(job.job_id, 'owner-1') is True
    assert store.owns_lease(job.job_id, 'owner-2') is False
    assert store.renew_lease(job.job_id, 'owner-2', 120) is False
    assert store.renew_lease(job.job_id, 'owner-1', 120) is True
    assert store.set_progress(job.job_id, 'owner-2', {'states': []}) is False
    state = {'tree': 'a' * 40, 'parent': 'b' * 40, 'message_sha256': 'c' * 64}
    assert store.set_progress(job.job_id, 'owner-1',
                              {'states': [state], 'notify_started': False}) is True
    assert store.set_progress(job.job_id, 'owner-1',
                              {'states': [state], 'notify_started': True}) is True
    assert store.get(job.job_id).progress['notify_started'] is True
    # Oversized progress/result are bounded placeholders.
    assert store.set_progress(job.job_id, 'owner-1', {'blob': 'x' * 20000}) is True
    assert store.get(job.job_id).progress == {'truncated': True}
    assert store.complete(job.job_id, 'owner-2', result={'status': 'pushed'}) is False

    # Expired lease reclaim increments attempts; exhaustion cleanup ignores scope filters.
    clock[0] += 121.0
    reclaimed = store.claim_next('owner-2', 120, kinds=('publish_review',),
                                 scope_keys={'u1'})
    assert reclaimed.job_id == job.job_id and reclaimed.attempts == 2
    assert reclaimed.lease_owner == 'owner-2'
    assert store.defer(job.job_id, 'owner-2', 5) is True
    deferred = store.get(job.job_id)
    assert deferred.status == 'pending' and deferred.attempts == 1
    assert deferred.available_at == pytest.approx(clock[0] + 5)
    clock[0] += 5.0
    claimed3 = store.claim_next('owner-3', 120, kinds=('publish_review',),
                                scope_keys={'u1'})
    assert claimed3 is not None and claimed3.attempts == 2
    assert store.fail(job.job_id, 'owner-3', 'boom', retryable=True,
                      retry_delays=(7, 30, 120)) == 'pending'
    retried = store.get(job.job_id)
    assert retried.attempts == 2 and retried.available_at == pytest.approx(clock[0] + 30)
    assert store.cancel(job.job_id, 'wrong-owner') is False
    assert store.cancel(job.job_id) is True
    assert store.get(job.job_id).status == 'cancelled'
    assert store.cancel(job.job_id) is False

    completed = store.enqueue_claimed('publish_review', {'a': 1}, subject_id='r2',
                                      scope_key='u2', owner='o-c', lease_seconds=120)
    assert store.complete(completed.job_id, 'o-c', result={'blob': 'x' * 20000}) is True
    done = store.get(completed.job_id)
    assert done.status == 'succeeded' and done.result == {'truncated': True}
    assert store.list_jobs(status='succeeded') == [done]
    with pytest.raises(ValueError):
        store.list_jobs(limit=0)

    failed = store.enqueue_claimed('publish_review', {'a': 1}, subject_id='r3',
                                   scope_key='u3', owner='o-f', lease_seconds=120)
    assert store.fail(failed.job_id, 'o-f', 'token secret-value? ' + 'x' * 2000,
                      retryable=False, result={'status': 'failed',
                                               'branch_url': 'u'}) == 'failed'
    row = store.get(failed.job_id)
    assert row.status == 'failed' and row.result['status'] == 'failed'
    assert '\n' not in row.last_error

    # Orphan expiry and out-of-scope expired-attempt cleanup.
    orphan = store.enqueue('publish_review', {'a': 1}, subject_id='r4', scope_key='gone')
    clock[0] += 100.0
    with sqlite3.connect(store.db_path) as conn:
        conn.execute('UPDATE jobs SET updated_at = ? WHERE job_id = ?',
                     (clock[0] - 200000.0, orphan.job_id))
        conn.commit()
    assert store.active_publication('r4') is None
    assert store.expire_orphans(max_age_seconds=86400) >= 1
    stale = store.get(orphan.job_id)
    assert stale.status == 'failed' and stale.last_error == 'Publication job expired'

    exhausted = store.enqueue_claimed('publish_review', {'a': 1}, subject_id='r5',
                                      scope_key='absent', owner='o-x',
                                      lease_seconds=1, max_attempts=1)
    clock[0] += 2.0
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE jobs SET status='running', lease_owner='o-x', attempts=1, "
                     "lease_expires_at=? WHERE job_id=?", (clock[0] - 1, exhausted.job_id))
        conn.commit()
    assert store.claim_next('o-y', 120, kinds=('publish_review',), scope_keys=set()) is None
    done_exhausted = store.get(exhausted.job_id)
    assert done_exhausted.status == 'failed'
    assert done_exhausted.last_error == 'Lease expired; retries exhausted'


def test_pg_job_store_enqueue_claimed_rolls_back_between_statements(monkeypatch):
    statements = []
    counts = {'commit': 0, 'rollback': 0, 'close': 0}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=()):
            statements.append(sql)
            if sql.lstrip().startswith('UPDATE jobs'):
                raise RuntimeError('update failed')

        def fetchone(self):
            return None

    class Connection:
        autocommit = False

        def cursor(self, *args, **kwargs):
            return Cursor()

        def commit(self):
            counts['commit'] += 1

        def rollback(self):
            counts['rollback'] += 1

        def close(self):
            counts['close'] += 1

    monkeypatch.setattr(job_store_module.psycopg2, 'connect',
                        lambda **kwargs: Connection())
    store = object.__new__(PgJobStore)
    store._connection = dict(host='h', port=1, dbname='d', user='u', password='p')
    store._now = lambda: 1000.0
    with pytest.raises(RuntimeError, match='update failed'):
        store.enqueue_claimed('publish_review', {'a': 1}, subject_id='r1',
                              scope_key='u1', owner='o1', lease_seconds=120)
    assert counts == {'commit': 0, 'rollback': 1, 'close': 1}
    assert any('INSERT INTO jobs' in sql for sql in statements)
    assert any('UPDATE jobs' in sql for sql in statements)
    assert not any('COMMIT' in sql.upper() for sql in statements)


def test_sqlite_enqueue_claimed_rolls_back_with_no_orphan_and_claim_race(
        tmp_path):
    store = JobStore(tmp_path / 'jobs.db')
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("""CREATE TRIGGER fail_claim_update BEFORE UPDATE ON jobs
                        BEGIN SELECT RAISE(ABORT, 'update failed'); END""")
    with pytest.raises(sqlite3.DatabaseError, match='update failed'):
        store.enqueue_claimed('publish_review', {'a': 1}, subject_id='r1',
                              scope_key='u1', owner='o1', lease_seconds=120)
    assert store.list_jobs() == []
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM jobs').fetchone() == (0,)
        conn.execute('DROP TRIGGER fail_claim_update')
    job = store.enqueue('publish_review', {'a': 2}, subject_id='r2', scope_key='u1')
    barrier = threading.Barrier(6)

    def claim(index):
        barrier.wait(timeout=10)
        return store.claim_next(f'owner-{index}', 120, kinds=('publish_review',),
                               scope_keys={'u1'})

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(claim, range(6)))
    winners = [row for row in results if row is not None]
    assert len(winners) == 1 and winners[0].job_id == job.job_id
    assert winners[0].lease_owner.startswith('owner-') and winners[0].attempts == 1


def test_claim_next_preserves_orphans_and_terminalizes_exhausted_leases(tmp_path):
    clock = [1000.0]
    store = JobStore(tmp_path / 'jobs.db', now=lambda: clock[0])
    pending = store.enqueue('publish_review', {'p': 1}, subject_id='r1', scope_key='u1')
    exhausted = store.enqueue_claimed('publish_review', {'e': 1}, subject_id='r2',
                                      scope_key='other', owner='old', lease_seconds=1,
                                      max_attempts=1)
    clock[0] += 86401.0
    assert store.active_publication('r1') is None
    claimed = store.claim_next('fresh', 120, kinds=('publish_review',),
                               scope_keys={'u1'})
    assert claimed is not None and claimed.job_id == pending.job_id
    exhausted_row = store.get(exhausted.job_id)
    assert exhausted_row.status == 'failed'
    assert exhausted_row.last_error == 'Lease expired; retries exhausted'
    orphan = store.enqueue('publish_review', {'o': 1}, subject_id='r3', scope_key='u1')
    clock[0] += 86401.0
    assert store.expire_orphans(max_age_seconds=86400) == 2
    assert store.get(orphan.job_id).last_error == 'Publication job expired'


def _job_row_dict(**overrides):
    now = 1000.0
    row = dict(
        job_id='j1', kind='publish_review', subject_id='r1', scope_key='u1',
        idempotency_key=None, payload_json='{"a":1}', progress_json='{}',
        status='running', attempts=1, max_attempts=3, available_at=now,
        lease_owner='o1', lease_expires_at=1120.0, last_error='',
        result_json='', created_at=now, updated_at=now, finished_at=None)
    row.update(overrides)
    return row


def test_fake_pg_parity_claim_expiry_lease_progress_and_fail(monkeypatch):
    class Shared:
        def __init__(self):
            self.executed = []
            self.results = []
            self.counts = {'commit': 0, 'rollback': 0, 'close': 0}

        def add(self, row=None, rowcount=0, rows=None):
            self.results.append((row, rowcount, rows))

    shared = Shared()

    class Cursor:
        def __init__(self):
            self.row = None
            self.rowcount = 0
            self.rows = []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            shared.executed.append((sql, list(params) if params is not None else None))
            self.row, self.rowcount, self.rows = (
                shared.results.pop(0) if shared.results else (None, 0, None))

        def fetchone(self):
            return self.row

        def fetchall(self):
            return self.rows if self.rows is not None else []

    class Connection:
        autocommit = False

        def cursor(self, *args, **kwargs):
            return Cursor()

        def commit(self):
            shared.counts['commit'] += 1

        def rollback(self):
            shared.counts['rollback'] += 1

        def close(self):
            shared.counts['close'] += 1

    monkeypatch.setattr(job_store_module.psycopg2, 'connect',
                        lambda **kwargs: Connection())
    store = object.__new__(PgJobStore)
    store._connection = dict(host='h', port=1, dbname='d', user='u', password='p')
    store._now = lambda: 1000.0

    shared.add(rowcount=2)
    shared.add(rowcount=1)
    assert store.expire_orphans() == 3
    orphan_sql, orphan_params = shared.executed[0]
    assert "CASE WHEN kind='publish_review'" in orphan_sql
    assert "updated_at <= %s" in orphan_sql
    assert orphan_params == ['Publication job expired', 'Job expired',
                             1000.0, 1000.0, -85400.0]
    assert 'lease_expires_at <= %s AND attempts >= max_attempts' in shared.executed[1][0]

    shared.executed.clear()
    shared.add(rowcount=0)
    shared.add(row=_job_row_dict(), rowcount=1)
    claimed = store.claim_next('owner-pg', 120, kinds=('publish_review',),
                               scope_keys={'u1'})
    assert claimed.job_id == 'j1' and claimed.status == 'running'
    cleanup_sql, cleanup_params = shared.executed[0]
    claim_sql, claim_params = shared.executed[1]
    assert 'updated_at <= %s' not in cleanup_sql
    assert cleanup_params == ['Lease expired; retries exhausted', 1000.0, 1000.0, 1000.0]
    assert 'FOR UPDATE SKIP LOCKED' in claim_sql and 'RETURNING *' in claim_sql
    assert "(kind != 'publish_review' AND scope_key = '')" in claim_sql
    assert "scope_key != '' AND scope_key IN (%s)" in claim_sql
    assert claim_params == ['owner-pg', 1120.0, 1000.0, 1000.0, 1000.0,
                            'publish_review', 'u1']
    assert shared.counts['commit'] >= 1

    shared.executed.clear()
    shared.add(rowcount=1)
    assert store.renew_lease('j1', 'owner-pg', 120) is True
    renew_sql, renew_params = shared.executed[-1]
    assert 'lease_owner=%s' in renew_sql and renew_params == [1120.0, 1000.0, 'j1', 'owner-pg']

    shared.executed.clear()
    shared.add(rowcount=1)
    assert store.set_progress('j1', 'owner-pg', {'states': [], 'notify_started': True}) is True
    progress_sql, progress_params = shared.executed[-1]
    assert 'progress_json=%s' in progress_sql and 'lease_owner=%s' in progress_sql
    assert progress_params == ['{"notify_started":true,"states":[]}', 1000.0,
                               'j1', 'owner-pg']

    shared.executed.clear()
    shared.add(row=_job_row_dict(attempts=1), rowcount=1)
    shared.add(rowcount=1)
    assert store.fail('j1', 'owner-pg', 'boom', retryable=True, retry_delays=(5,)) == 'pending'
    assert 'FOR UPDATE' in shared.executed[0][0]
    retry_sql, retry_params = shared.executed[1]
    assert "status='pending'" in retry_sql and retry_params[0] == 1005.0
    assert retry_params[1] == 'boom' and retry_params[-1] == 'j1'


# ---------------------------------------------------------------------------
# Git publication replay


def _git(cwd, *args, check=True):
    result = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True,
                            timeout=30)
    if check and result.returncode != 0:
        raise AssertionError(f'git {args} failed: {result.stderr}')
    return result.stdout.strip()


@pytest.fixture
def git_fixture(tmp_path):
    origin = tmp_path / 'origin.git'
    work = tmp_path / 'work'
    _git(tmp_path, 'init', '--bare', str(origin))
    _git(tmp_path, 'init', '-b', 'main', str(work))
    _git(work, 'config', 'user.email', 'test@example.invalid')
    _git(work, 'config', 'user.name', 'Test')
    (work / 'processor.py').write_text(
        'def pick(items, index):\n    return items[index]\n', encoding='utf-8')
    _git(work, 'add', 'processor.py')
    _git(work, 'commit', '-m', 'base')
    _git(work, 'remote', 'add', 'origin', origin.as_uri())
    _git(work, 'push', '-u', 'origin', 'main')
    return work, origin


def _service(work, origin):
    from services.github_service import GitHubService
    service = GitHubService(work.parent / 'repos')
    service.repos['u1'] = RepositoryInfo(
        user_id='u1', repo_url=origin.as_uri(), base_branch='main',
        local_path=str(work), current_branch='main')
    return service


@pytest.mark.asyncio
async def test_git_publish_replay_checkpoint_long_message_and_failures(git_fixture):
    work, origin = git_fixture
    service = _service(work, origin)
    fixes = [dict(target_file='processor.py', original_code='return items[index]',
                  suggested_code='return None')]
    states = []

    def checkpoint(state):
        assert set(state) == {'tree', 'parent', 'message_sha256'}
        assert len(state['message_sha256']) == 64 and 'message' not in state
        states.append(state)
        return True

    message = 'AutoCure: long message\n\n' + ('x' * 20000)
    sha = await service.publish_fixes('u1', 'main', 'review/replay', fixes, message,
                                      'token', on_expected=checkpoint)
    assert sha and len(sha) == 40 and len(states) == 1
    branch_ref = 'refs/heads/review/replay'
    assert _git(origin, 'rev-parse', branch_ref) == sha
    commit_count = _git(origin, 'rev-list', '--count', 'main')

    # Advance base after push; replay by stored candidate must still succeed.
    (work / 'processor.py').write_text(
        'def pick(items, index):\n    return items[index]  # advanced\n', encoding='utf-8')
    _git(work, 'add', 'processor.py')
    _git(work, 'commit', '-m', 'advance main')
    _git(work, 'push', 'origin', 'main')
    calls = []
    replayed = await service.publish_fixes(
        'u1', 'main', 'review/replay', fixes, message, 'token',
        replay_state={'states': states}, on_expected=lambda state: calls.append(state))
    assert replayed == sha and calls == []
    assert _git(origin, 'rev-parse', branch_ref) == sha
    assert _git(origin, 'rev-list', '--count', 'main') == str(int(commit_count) + 1)

    # Different fixes/message on existing branch return None without matching candidates.
    other_fixes = [dict(target_file='processor.py', original_code='return items[index]',
                        suggested_code='return items[0]')]
    assert await service.publish_fixes('u1', 'main', 'review/replay', other_fixes,
                                       message, 'token') is None
    assert await service.publish_fixes('u1', 'main', 'review/replay', fixes,
                                       'different message', 'token') is None

    # Callback failures abort before push and propagate dedicated error.
    advanced_fixes = [dict(
        target_file='processor.py', original_code='return items[index]  # advanced',
        suggested_code='return items[0]')]

    def fail_false(state):
        return False

    def fail_raise(state):
        raise ValueError('checkpoint store failed')

    for callback in (fail_false, fail_raise):
        with pytest.raises(PublicationCheckpointError):
            await service.publish_fixes('u1', 'main', 'review/blocked', advanced_fixes,
                                        'msg', 'token', on_expected=callback)
        assert _git(origin, 'rev-parse', '--verify', 'refs/heads/review/blocked',
                    check=False) == ''


@pytest.mark.asyncio
async def test_git_publish_post_push_race_reconciles_to_success(git_fixture, monkeypatch):
    work, origin = git_fixture
    service = _service(work, origin)
    fixes = [dict(target_file='processor.py', original_code='return items[index]',
                  suggested_code='return None')]
    import threading
    from services import github_service
    real_run = github_service._run_git
    barrier = threading.Barrier(2)
    ls_calls = {'count': 0}

    def racing_git(*args, **options):
        result = real_run(*args, **options)
        if args and args[0] == 'ls-remote' and 'refs/heads/review/race' in args:
            ls_calls['count'] += 1
            if ls_calls['count'] <= 2:
                barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(github_service, '_run_git', racing_git)
    results = await asyncio.gather(
        service.publish_fixes('u1', 'main', 'review/race', fixes, 'same message', 'token'),
        service.publish_fixes('u1', 'main', 'review/race', fixes, 'same message', 'token'),
        return_exceptions=True)
    assert all(isinstance(value, str) and len(value) == 40 for value in results), results
    assert results[0] == results[1]
    assert _git(origin, 'rev-parse', 'refs/heads/review/race') == results[0]
    _git(work, 'cat-file', '-e', results[0])
    assert not (work / '.git' / 'FETCH_HEAD').exists()


def _commit_state(work, sha):
    tree = _git(work, 'rev-parse', '--verify', f'{sha}^{{tree}}')
    parent = _git(work, 'rev-parse', '--verify', f'{sha}^')
    raw = subprocess.run(['git', 'log', '-1', '--format=%B', sha], cwd=work,
                         capture_output=True, timeout=30).stdout
    return {'tree': tree, 'parent': parent,
            'message_sha256': hashlib.sha256(raw).hexdigest()}


@pytest.mark.asyncio
async def test_git_publish_temp_ref_fallback_ignores_fetch_head_and_cleans_refs(
        git_fixture, monkeypatch):
    work, origin = git_fixture
    service = _service(work, origin)
    fixes = [dict(target_file='processor.py', original_code='return items[index]',
                  suggested_code='return None')]
    branch = 'review/fallback'
    sha = await service.publish_fixes('u1', 'main', branch, fixes, 'fallback message',
                                      'token')
    assert sha
    state = _commit_state(work, sha)
    fetch_head = work / '.git' / 'FETCH_HEAD'
    fetch_head.write_bytes(b'initial sentinel\n')
    from services import github_service
    real_run = github_service._run_git
    fetch_args = []

    def failing_exact_git(*args, **options):
        if args and args[0] == 'fetch':
            fetch_args.append(args)
            if args[-1] == sha:
                fetch_head.write_bytes(b'concurrent pull sentinel\n')
                raise subprocess.CalledProcessError(1, ['git', *args])
            if args[-1].startswith(f'refs/heads/{branch}:refs/autocure-verify/'):
                fetch_head.write_bytes(b'fallback pull sentinel\n')
        return real_run(*args, **options)

    monkeypatch.setattr(github_service, '_run_git', failing_exact_git)
    replayed = await service.publish_fixes(
        'u1', 'main', branch, fixes, 'fallback message', 'token',
        replay_state={'states': [state]})
    assert replayed == sha
    assert fetch_args[0][-1] == sha
    assert fetch_args[1][-1].startswith(
        f'refs/heads/{branch}:refs/autocure-verify/')
    assert all('--no-write-fetch-head' in args for args in fetch_args)
    assert fetch_head.read_bytes() == b'fallback pull sentinel\n'
    assert _git(work, 'for-each-ref', '--format=%(refname)',
                'refs/autocure-verify') == ''


@pytest.mark.asyncio
async def test_git_replay_state_validation_and_ls_remote_ref_parsing(
        git_fixture, monkeypatch):
    work, origin = git_fixture
    service = _service(work, origin)
    fixes = [dict(target_file='processor.py', original_code='return items[index]',
                  suggested_code='return None')]
    branch = 'review/parse'
    message = 'parse message'
    sha = await service.publish_fixes('u1', 'main', branch, fixes, message, 'token')
    state = _commit_state(work, sha)

    checkpoints = []

    def record_checkpoint(value):
        checkpoints.append(value)
        return True

    async def publish(replay_state):
        return await service.publish_fixes(
            'u1', 'main', branch, fixes, message, 'token',
            replay_state=replay_state, on_expected=record_checkpoint)

    for bad in (None, 'bad', {}, {'states': 'bad'},
                {'states': [{'tree': state['tree']}]},
                {'states': [dict(state, message_sha256='not-hex')]},
                {'tree': state['tree']}):
        assert await publish(bad) is None
    assert await publish(dict(state)) == sha

    from services import github_service
    real_run = github_service._run_git
    ref = f'refs/heads/{branch}'

    def ls_result(output):
        def fake_git(*args, **options):
            if args and args[0] == 'ls-remote' and args[-1] == ref:
                return subprocess.CompletedProcess(
                    ['git', *args], 0, stdout=output.encode(), stderr=b'')
            return real_run(*args, **options)
        return fake_git

    monkeypatch.setattr(github_service, '_run_git', ls_result(
        f"{sha}\trefs/heads/prefix/{ref}\n"
        f"{sha}\trefs/remotes/origin/review/parse\n"
        f"malformed line\n"
        f"{sha}\t{ref}\n"))
    assert checkpoints == []
    assert await publish({'states': [state]}) == sha
    assert checkpoints == []

    monkeypatch.setattr(github_service, '_run_git', ls_result(
        f"{sha}\trefs/heads/prefix/{ref}\n"))
    assert await publish({'states': [state]}) is None
    assert _git(origin, 'rev-parse', ref) == sha

    monkeypatch.setattr(github_service, '_run_git', ls_result(
        f"not-a-sha\t{ref}\n"))
    assert await publish({'states': [state]}) is None

    monkeypatch.setattr(github_service, '_run_git', ls_result(
        f"{sha}\t{ref}\n{'a' * 40}\t{ref}\n"))
    assert await publish({'states': [state]}) is None
    assert _git(origin, 'rev-parse', ref) == sha


@pytest.mark.asyncio
async def test_git_replay_enforces_origin_push_origin_and_repo_identity(
        git_fixture, monkeypatch):
    work, origin = git_fixture
    service = _service(work, origin)
    fixes = [dict(target_file='processor.py', original_code='return items[index]',
                  suggested_code='return None')]
    branch = 'review/identity'
    message = 'identity message'
    sha = await service.publish_fixes('u1', 'main', branch, fixes, message, 'token')
    state = _commit_state(work, sha)
    other = (work.parent / 'other.git').as_uri()

    _git(work, 'remote', 'set-url', '--push', 'origin', other)
    assert await service.publish_fixes(
        'u1', 'main', branch, fixes, message, 'token',
        replay_state={'states': [state]}) is None
    fresh = 'review/identity-push'
    assert await service.publish_fixes('u1', 'main', fresh, fixes, message,
                                       'token') is None
    assert _git(origin, 'for-each-ref', '--format=%(refname)',
                f'refs/heads/{fresh}') == ''
    _git(work, 'remote', 'set-url', '--push', 'origin', origin.as_uri())

    _git(work, 'remote', 'set-url', 'origin', other)
    assert await service.publish_fixes(
        'u1', 'main', branch, fixes, message, 'token',
        replay_state={'states': [state]}) is None
    _git(work, 'remote', 'set-url', 'origin', origin.as_uri())

    from services import github_service
    real_run = github_service._run_git
    swapped = {'done': False}

    def swap_repo_during_replay(*args, **options):
        result = real_run(*args, **options)
        if args and args[0] == 'ls-remote' and not swapped['done']:
            swapped['done'] = True
            service.repos['u1'] = RepositoryInfo(
                user_id='u1', repo_url=origin.as_uri(), base_branch='main',
                local_path=str(work), current_branch='main')
        return result

    monkeypatch.setattr(github_service, '_run_git', swap_repo_during_replay)
    assert await service.publish_fixes(
        'u1', 'main', branch, fixes, message, 'token',
        replay_state={'states': [state]},
        on_expected=lambda value: pytest.fail('unexpected checkpoint call')) is None
    assert _git(origin, 'rev-parse', f'refs/heads/{branch}') == sha


@pytest.mark.asyncio
async def test_git_publish_callback_async_false_and_cause_preserved(git_fixture):
    work, origin = git_fixture
    service = _service(work, origin)
    fixes = [dict(target_file='processor.py', original_code='return items[index]',
                  suggested_code='return None')]
    seen = []

    async def async_checkpoint(state):
        seen.append(state)

    sha = await service.publish_fixes(
        'u1', 'main', 'review/callback-ok', fixes, 'callback message', 'token',
        on_expected=async_checkpoint)
    assert sha and len(seen) == 1

    async def async_false(state):
        return False

    with pytest.raises(PublicationCheckpointError):
        await service.publish_fixes(
            'u1', 'main', 'review/callback-false', fixes, 'callback message',
            'token', on_expected=async_false)
    assert _git(origin, 'for-each-ref', '--format=%(refname)',
                'refs/heads/review/callback-false') == ''

    class CallbackBoom(ValueError):
        pass

    def failing_checkpoint(state):
        raise CallbackBoom('checkpoint failed')

    with pytest.raises(PublicationCheckpointError) as exc_info:
        await service.publish_fixes(
            'u1', 'main', 'review/callback-raise', fixes, 'callback message',
            'token', on_expected=failing_checkpoint)
    assert isinstance(exc_info.value.__cause__, CallbackBoom)
    assert _git(origin, 'for-each-ref', '--format=%(refname)',
                'refs/heads/review/callback-raise') == ''


# ---------------------------------------------------------------------------
# Publication outbox API, active jobs and cleanup


@pytest.mark.asyncio
async def test_publication_outbox_live_success_failure_and_batch_normalization(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    broadcasts = []

    async def record_broadcast(data):
        broadcasts.append(data)

    monkeypatch.setattr(main.manager, 'broadcast_dashboard', record_broadcast)
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-api',
                   repo_url='https://github.com/example/durable-api')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        reports = main.get_report_store()
        report_id = _save_report(main, tmp_path, 'durable-api', proposals=[dict(
            target_file='processor.py', original_code='return items[index]',
            suggested_code='return None', line_number=2, explanation='bounds',
            custom='keep-me')])
        github.publish_fixes = AsyncMock(return_value='abc123')
        response = await http.post('/api/v1/fix/apply/durable-api',
                                   json=dict(report_id=report_id,
                                             branch_name='review/live'))
        assert response.status_code == 200 and response.json()['status'] == 'queued'
        jobs = main.get_job_store().list_jobs(kind=main.PUBLISH_JOB_KIND,
                                              status='succeeded')
        job = next(j for j in jobs if j.subject_id == report_id)
        assert job.result['status'] == 'pushed'
        assert reports.get(report_id).fix_status == 'pushed'
        assert github.publish_fixes.await_args.args[3][0]['custom'] == 'keep-me'
        assert github.publish_fixes.await_args.args[3][0]['line_number'] == 2
        assert main._publishing_reports == set()

        report_fail = _save_report(main, tmp_path, 'durable-api')
        github.publish_fixes = AsyncMock(return_value=None)
        response = await http.post('/api/v1/fix/apply/durable-api',
                                   json=dict(report_id=report_fail,
                                             branch_name='review/fail'))
        assert response.status_code == 200
        failed_job = next(j for j in main.get_job_store().list_jobs(
            kind=main.PUBLISH_JOB_KIND) if j.subject_id == report_fail)
        assert failed_job.status == 'failed'
        assert failed_job.last_error == 'Publication failed'
        assert failed_job.result == {'status': 'failed'}
        assert reports.get(report_fail).fix_status == 'failed'
        assert any(event.get('fix_status') == 'failed' and
                   event.get('report_id') == report_fail for event in broadcasts)

        # Batch normalization keeps exact keys and validates optional fields.
        github.publish_fixes = AsyncMock(return_value='def456')
        batch = dict(
            branch_name='review/batch',
            commit_message='batch message',
            fixes=[dict(target_file='processor.py', original_code='return items[index]',
                        suggested_code='return items[0]', explanation='why',
                        line_number=1, unexpected='drop-me')],
        )
        response = await http.post('/api/v1/repo/durable-api/apply-fix', json=batch)
        assert response.status_code == 200
        batch_args = github.publish_fixes.await_args.args
        assert batch_args[3] == [dict(target_file='processor.py',
                                      original_code='return items[index]',
                                      suggested_code='return items[0]',
                                      explanation='why', line_number=1)]
        batch_job = next(j for j in main.get_job_store().list_jobs(
            kind=main.PUBLISH_JOB_KIND) if j.payload.get('branch_name') == 'review/batch')
        normalized = batch_job.payload['fixes'][0]
        assert set(normalized) == {'target_file', 'original_code', 'suggested_code',
                                   'explanation', 'line_number'}
        for bad_fix in (
            dict(target_file='processor.py', original_code='x', suggested_code='y',
                 explanation=5),
            dict(target_file='processor.py', original_code='x', suggested_code='y',
                 line_number=0),
            dict(target_file='processor.py', original_code='x', suggested_code='y',
                 line_number=True),
        ):
            bad = await http.post('/api/v1/repo/durable-api/apply-fix',
                                  json=dict(branch_name='review/bad', fixes=[bad_fix]))
            assert bad.status_code == 400
        with pytest.raises(main.HTTPException) as exc:
            monkeypatch.setattr(main.config, 'max_request_bytes', 128)
            main._publication_payload(None, 'durable-api', main.user_registrations['durable-api'],
                                      batch['fixes'], 'review/oversize', 'x' * 500)
        assert exc.value.status_code == 400 and exc.value.detail == 'Publication payload exceeds limits'


@pytest.mark.asyncio
async def test_active_jobs_flags_validation_order_and_job_store_error(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-active',
                   repo_url='https://github.com/example/durable-active')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        report_id = _save_report(main, tmp_path, 'durable-active')
        store = main.get_job_store()
        job = store.enqueue('publish_review', {'report_id': report_id, 'user_id': 'durable-active'},
                            subject_id=report_id, scope_key='durable-active')
        assert report_id not in main._publishing_reports
        detail = (await http.get(f'/api/v1/reports/{report_id}')).json()
        assert detail['publishing'] is True
        listing = (await http.get('/api/v1/reports?user_id=durable-active')).json()
        assert next(r for r in listing['reports']
                    if r['report_id'] == report_id)['publishing'] is True
        duplicate = await http.post('/api/v1/repo/durable-active/apply-fix',
                                    json=dict(report_id=report_id,
                                              branch_name='review/duplicate'))
        assert duplicate.status_code == 409
        assert duplicate.json()['detail'] == 'This report is already being published'
        deleted = await http.delete(f'/api/v1/reports/{report_id}')
        assert deleted.status_code == 409
        assert 'Wait for the review branch push' in deleted.json()['detail']

        # Existing pushed-report error takes precedence over active job.
        main.get_report_store().update_branch_info(report_id, 'x', '', '', 'pushed')
        pushed = await http.post('/api/v1/repo/durable-active/apply-fix',
                                 json=dict(report_id=report_id,
                                           branch_name='review/pushed'))
        assert pushed.status_code == 409
        assert pushed.json()['detail'] == 'This report already has a review branch'
        assert store.cancel(job.job_id) is True

        # Orphaned active job is ignored and terminalized.
        report_old = _save_report(main, tmp_path, 'durable-active')
        old_job = store.enqueue('publish_review', {'report_id': report_old},
                                subject_id=report_old, scope_key='durable-active')
        with sqlite3.connect(store.db_path) as conn:
            conn.execute('UPDATE jobs SET updated_at=? WHERE job_id=?',
                         (time.time() - main.JOB_ORPHAN_SECONDS - 10, old_job.job_id))
            conn.commit()
        assert (await http.get(f'/api/v1/reports/{report_old}')).json()['publishing'] is False
        store.expire_orphans(max_age_seconds=main.JOB_ORPHAN_SECONDS)
        assert store.get(old_job.job_id).status == 'failed'

        # Job store outage: meta/list fall back without 503, apply/delete return 503.
        report_error = _save_report(main, tmp_path, 'durable-active')
        original = main.get_job_store
        monkeypatch.setattr(main, 'get_job_store',
                            lambda: (_ for _ in ()).throw(RuntimeError('store down')))
        meta = await http.get(f'/api/v1/reports/{report_error}')
        assert meta.status_code == 200 and meta.json()['publishing'] is False
        apply_error = await http.post('/api/v1/repo/durable-active/apply-fix',
                                      json=dict(report_id=report_error,
                                                branch_name='review/store-down'))
        assert apply_error.status_code == 503
        assert apply_error.json()['detail'] == 'Publication queue unavailable'
        delete_error = await http.delete(f'/api/v1/reports/{report_error}')
        assert delete_error.status_code == 503
        assert delete_error.json()['detail'] == 'Publication queue unavailable'
        monkeypatch.setattr(main, 'get_job_store', original)


@pytest.mark.asyncio
async def test_publication_response_failure_cancels_job_and_lock_claim(monkeypatch):
    import main
    from distributed import acquire_lock
    from fastapi import BackgroundTasks
    store = JobStore(Path(os.environ['AUTOCURE_DATA_ROOT']) / 'data' / 'jobs.db')
    monkeypatch.setattr(main, 'get_job_store', lambda: store)
    fake = FakeLockRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    report_id = 'failed-send-job'
    job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'report_id': report_id},
                                subject_id=report_id, scope_key='u1',
                                owner='owner-claim', lease_seconds=120)
    owner = job.lease_owner
    key = f'{main.PUBLISH_LOCK_PREFIX}{report_id}'
    assert await acquire_lock(fake, key, owner, ttl=300) is True
    response = main._PublicationResponse(
        {'status': 'queued'}, report_id, BackgroundTasks(), lock_redis=fake,
        lock_owner=owner, job_id=job.job_id, job_owner=owner,
        job_attempted=[False])

    async def failing_send(message):
        if message['type'] == 'http.response.start':
            raise RuntimeError('client went away')

    with pytest.raises(RuntimeError, match='client went away'):
        await response({'type': 'http', 'method': 'POST'}, AsyncMock(), failing_send)
    assert key not in fake.locks
    assert report_id not in main._publishing_reports
    assert report_id not in main._publishing_claim_owners
    assert store.get(job.job_id).status == 'cancelled'


# ---------------------------------------------------------------------------
# Executor cancellation, lease fencing, heartbeat and markers


@pytest.mark.asyncio
async def test_executor_task_cancellation_defers_and_handler_cancelled_fails(
        tmp_path, monkeypatch):
    import main
    clock = [1000.0]
    store = JobStore(tmp_path / 'jobs.db', now=lambda: clock[0])
    monkeypatch.setattr(main, 'get_job_store', lambda: store)
    job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 1}, subject_id='r1',
                                scope_key='u1', owner='claim-owner', lease_seconds=120)
    entered = asyncio.Event()

    async def slow_payload(payload, *, context):
        entered.set()
        await asyncio.sleep(60)
        return {'status': 'pushed'}

    monkeypatch.setattr(main, '_execute_publication_payload', slow_payload)
    task = asyncio.create_task(main._execute_claimed_job(job, mode='live'))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    deferred = store.get(job.job_id)
    assert deferred.status == 'pending' and deferred.attempts == 0
    assert deferred.lease_owner == ''

    job2 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 1}, subject_id='r2',
                                 scope_key='u1', owner='claim-owner-2', lease_seconds=120)

    async def cancelled_payload(payload, *, context):
        raise asyncio.CancelledError()

    monkeypatch.setattr(main, '_execute_publication_payload', cancelled_payload)
    with pytest.raises(asyncio.CancelledError):
        await main._execute_claimed_job(job2, mode='live')
    terminal = store.get(job2.job_id)
    assert terminal.status == 'failed' and terminal.last_error == 'Publication cancelled'
    job3 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 1}, subject_id='r3',
                                 scope_key='u1', owner='claim-owner-3', lease_seconds=120)
    assert await main._execute_claimed_job(job3, mode='recovery') == {'status': 'cancelled'}
    assert store.get(job3.job_id).status == 'failed'


@pytest.mark.asyncio
async def test_executor_heartbeat_loss_and_exception_abandon_without_fail(
        tmp_path, monkeypatch):
    import main
    clock = [1000.0]
    store = JobStore(tmp_path / 'jobs.db', now=lambda: clock[0])
    monkeypatch.setattr(main, 'get_job_store', lambda: store)
    monkeypatch.setattr(main, 'JOB_HEARTBEAT_SECONDS', 0.01)
    entered = asyncio.Event()

    async def slow_payload(payload, *, context):
        entered.set()
        await asyncio.sleep(60)
        return {'status': 'pushed'}

    monkeypatch.setattr(main, '_execute_publication_payload', slow_payload)
    for mode in ('false', 'raise'):
        job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 1}, subject_id='r',
                                    scope_key='u1', owner=f'owner-{mode}', lease_seconds=120)
        if mode == 'false':
            monkeypatch.setattr(store, 'renew_lease', lambda *args, **kwargs: False)
        else:
            def failing_renew(*args, **kwargs):
                raise RuntimeError('store down')
            monkeypatch.setattr(store, 'renew_lease', failing_renew)
        entered.clear()
        result = await asyncio.wait_for(
            main._execute_claimed_job(job, mode='recovery'), timeout=5)
        assert result == {'status': 'lease_lost'}
        row = store.get(job.job_id)
        assert row.status == 'running' and row.lease_owner == f'owner-{mode}'
        assert row.last_error == ''
        store.cancel(job.job_id)


@pytest.mark.asyncio
async def test_executor_catchall_retries_unexpected_errors_and_delays(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    monkeypatch.setattr(main, 'JOB_RETRY_DELAYS', (7, 30, 120))
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-errors',
                   repo_url='https://github.com/example/durable-errors')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        report_id = _save_report(main, tmp_path, 'durable-errors')
        payload = _payload(main, 'durable-errors', report_id)
        store = main.get_job_store()
        job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, payload,
                                    subject_id=report_id, scope_key='durable-errors',
                                    owner='claim-err', lease_seconds=120)
        now = time.time()
        with patch.object(main, 'get_github_service', side_effect=OSError('boom')):
            result = await main._execute_claimed_job(job, mode='recovery')
        assert result == {'status': 'failed'}
        row = store.get(job.job_id)
        assert row.status == 'pending' and row.attempts == 1
        assert row.last_error == 'OSError'
        assert now + 5 <= row.available_at <= now + 20
        assert main.get_report_store().get(report_id).fix_status == 'pending'
        store.cancel(job.job_id)

        # Store error inside failure bookkeeping cannot escape executor.
        job2 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, payload,
                                     subject_id=report_id, scope_key='durable-errors',
                                     owner='claim-err2', lease_seconds=120)
        monkeypatch.setattr(store, 'set_progress',
                            lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError('x')))
        with patch.object(github, 'publish_fixes', AsyncMock(return_value='abc123')):
            result = await main._execute_claimed_job(job2, mode='recovery')
        assert result == {'status': 'failed'}
        row2 = store.get(job2.job_id)
        assert row2.status == 'pending' and row2.last_error == 'OperationalError'
        store.cancel(job2.job_id)


@pytest.mark.asyncio
async def test_lease_fence_prevents_stale_failure_overwriting_pushed_report(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    broadcasts = []
    monkeypatch.setattr(main.manager, 'broadcast_dashboard',
                        lambda data: _append_async(broadcasts, data))
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-fence',
                   repo_url='https://github.com/example/durable-fence')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        broadcasts.clear()
        report_id = _save_report(main, tmp_path, 'durable-fence')
        payload = _payload(main, 'durable-fence', report_id)
        store = main.get_job_store()
        job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, payload,
                                    subject_id=report_id, scope_key='durable-fence',
                                    owner='stale-owner', lease_seconds=120)
        context = main._JobContext(job, store)
        context.ensure_lease = lambda: False
        states = {'pushed': False}

        async def publish_then_recovered(*args, **kwargs):
            main.get_report_store().update_branch_info(report_id, 'x', '', '', 'pushed')
            states['pushed'] = True
            return None

        with patch.object(github, 'publish_fixes', side_effect=publish_then_recovered):
            result = await main._execute_publication_payload(payload, context=context)
        assert result == {'status': 'lease_lost'}
        assert states['pushed'] is True
        assert main.get_report_store().get(report_id).fix_status == 'pushed'
        assert broadcasts == []
        store.cancel(job.job_id)


async def _append_async(target, item):
    target.append(item)


@pytest.mark.asyncio
async def test_notification_marker_gates_success_and_failure_side_effects(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    broadcasts = []
    monkeypatch.setattr(main.manager, 'broadcast_dashboard',
                        lambda data: _append_async(broadcasts, data))
    email = Mock()
    email.send_generic_email = AsyncMock(return_value=True)
    monkeypatch.setattr(main, 'get_email_service', lambda: email)
    monkeypatch.setattr(main.config.email, 'enable_notifications', True)
    monkeypatch.setattr(main.config.email, 'admin_email', 'to@example.invalid')
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-marker',
                   repo_url='https://github.com/example/durable-marker')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        broadcasts.clear()
        batch_fixes = [dict(target_file='processor.py', original_code='return items[index]',
                            suggested_code='return items[0]')]
        payload = _payload(main, 'durable-marker', None, branch='review/batch',
                           fixes=batch_fixes)
        store = main.get_job_store()
        job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, payload, subject_id='',
                                    scope_key='durable-marker', owner='marker-owner',
                                    lease_seconds=120)
        store.set_progress(job.job_id, 'marker-owner',
                           {'states': [], 'notify_started': True})
        job = store.get(job.job_id)
        context = main._JobContext(job, store)
        with patch.object(github, 'publish_fixes', AsyncMock(return_value='abc123')):
            result = await main._execute_publication_payload(payload, context=context)
        assert result['status'] == 'pushed'
        assert broadcasts == [] and email.send_generic_email.await_count == 0
        store.complete(job.job_id, 'marker-owner', result=result)

        # Failure path with marker already set also skips failed broadcast.
        job2 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, payload, subject_id='',
                                     scope_key='durable-marker', owner='marker-owner2',
                                     lease_seconds=120)
        store.set_progress(job2.job_id, 'marker-owner2',
                           {'states': [], 'notify_started': True})
        context2 = main._JobContext(store.get(job2.job_id), store)
        with patch.object(github, 'publish_fixes', AsyncMock(return_value=None)):
            result2 = await main._execute_publication_payload(payload, context=context2)
        assert result2 == {'status': 'failed'}
        assert broadcasts == []
        store.fail(job2.job_id, 'marker-owner2', 'Publication failed',
                   retryable=False, result=result2)


# ---------------------------------------------------------------------------
# Recovery worker


@pytest.mark.asyncio
async def test_recovery_worker_recovers_pending_expired_batch_and_malformed(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    monkeypatch.setattr(main, 'JOB_POLL_SECONDS', 0.01)
    monkeypatch.setattr(main, 'JOB_HEARTBEAT_SECONDS', 0.05)
    monkeypatch.setattr(main.config, 'workers', 1)
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-recover',
                   repo_url='https://github.com/example/durable-recover')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        store = main.get_job_store()

        async def wait_terminal(job_id, timeout=5):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                row = store.get(job_id)
                if row.status in ('succeeded', 'failed', 'cancelled'):
                    return row
                await asyncio.sleep(0.01)
            raise AssertionError(f'job {job_id} did not finish: {store.get(job_id)}')

        report_id = _save_report(main, tmp_path, 'durable-recover')
        payload = _payload(main, 'durable-recover', report_id, branch='review/pending')
        github.publish_fixes = AsyncMock(return_value='abc123')
        pending = store.enqueue(main.PUBLISH_JOB_KIND, payload, subject_id=report_id,
                                scope_key='durable-recover')
        done = await wait_terminal(pending.job_id)
        assert done.status == 'succeeded' and done.result['status'] == 'pushed'
        assert main.get_report_store().get(report_id).fix_status == 'pushed'
        assert github.publish_fixes.await_args.kwargs['on_expected'] is not None

        # Expired running lease with stored progress reuses replay state.
        report_exp = _save_report(main, tmp_path, 'durable-recover')
        payload_exp = _payload(main, 'durable-recover', report_exp, branch='review/expired')
        expired = store.enqueue_claimed(main.PUBLISH_JOB_KIND, payload_exp,
                                        subject_id=report_exp, scope_key='durable-recover',
                                        owner='dead-owner', lease_seconds=120)
        state = {'tree': 'a' * 40, 'parent': 'b' * 40, 'message_sha256': 'c' * 64}
        store.set_progress(expired.job_id, 'dead-owner',
                           {'states': [state], 'notify_started': False})
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("UPDATE jobs SET lease_expires_at=0 WHERE job_id=?",
                         (expired.job_id,))
            conn.commit()
        github.publish_fixes = AsyncMock(return_value='abc123')
        done_exp = await wait_terminal(expired.job_id)
        assert done_exp.status == 'succeeded' and done_exp.attempts == 2
        assert github.publish_fixes.await_args.kwargs['replay_state']['states'] == [state]

        # Batch recovery and handler-originated CancelledError terminal without killing loop.
        batch_payload = _payload(
            main, 'durable-recover', None, branch='review/batch-recover',
            fixes=[dict(target_file='processor.py', original_code='return items[index]',
                        suggested_code='return items[0]')])
        github.publish_fixes = AsyncMock(side_effect=[asyncio.CancelledError(), 'def456'])
        cancelled_job = store.enqueue(main.PUBLISH_JOB_KIND, batch_payload,
                                      subject_id='', scope_key='durable-recover')
        done_cancelled = await wait_terminal(cancelled_job.job_id)
        assert done_cancelled.status == 'failed'
        assert done_cancelled.last_error == 'Publication cancelled'
        batch_job = store.enqueue(main.PUBLISH_JOB_KIND, batch_payload,
                                  subject_id='', scope_key='durable-recover')
        done_batch = await wait_terminal(batch_job.job_id)
        assert done_batch.status == 'succeeded' and done_batch.result['status'] == 'pushed'

        # Malformed payload terminal failed, loop still alive for next valid job.
        malformed = store.enqueue(main.PUBLISH_JOB_KIND, {}, subject_id='',
                                  scope_key='durable-recover')
        bad = await wait_terminal(malformed.job_id)
        assert bad.status == 'failed' and bad.last_error == 'Invalid publication job payload'
        report_after = _save_report(main, tmp_path, 'durable-recover')
        payload_after = _payload(main, 'durable-recover', report_after,
                                 branch='review/after-malformed')
        github.publish_fixes = AsyncMock(return_value='abc123')
        after = store.enqueue(main.PUBLISH_JOB_KIND, payload_after,
                              subject_id=report_after, scope_key='durable-recover')
        assert (await wait_terminal(after.job_id)).status == 'succeeded'


@pytest.mark.asyncio
async def test_recovery_lock_contention_redis_fallback_and_local_claims(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    github.publish_fixes.reset_mock()
    monkeypatch.setattr(main, 'JOB_LOCK_RETRY_SECONDS', 0)
    monkeypatch.setattr(main, 'JOB_RETRY_DELAYS', (0, 0, 0))
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-locks',
                   repo_url='https://github.com/example/durable-locks')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        store = main.get_job_store()
        report_id = _save_report(main, tmp_path, 'durable-locks')
        payload = _payload(main, 'durable-locks', report_id, branch='review/locks')

        async def run_claimed(job, owner=None):
            claimed = store.claim_job(job.job_id, owner or f'owner-{time.time_ns()}', 120)
            assert claimed is not None
            await main._run_recovery_job(claimed)
            return store.get(job.job_id)

        # Lock held by another worker defers and refunds attempt.
        fake = FakeLockRedis()
        monkeypatch.setattr(main, '_active_redis', lambda: fake)
        monkeypatch.setattr(main.config, 'workers', 1)
        job = store.enqueue(main.PUBLISH_JOB_KIND, payload, subject_id=report_id,
                            scope_key='durable-locks')
        key = f'{main.PUBLISH_LOCK_PREFIX}{report_id}'
        fake.locks[key] = 'other-worker'
        row = await run_claimed(job)
        assert row.status == 'pending' and row.attempts == 0 and row.lease_owner == ''
        assert github.publish_fixes.await_count == 0
        fake.locks.pop(key)

        # Set-only local claim conflicts/defers; stale map-only entry is ignored.
        main._publishing_reports.add(report_id)
        main._publishing_claim_owners.pop(report_id, None)
        row = await run_claimed(job)
        assert row.status == 'pending' and row.attempts == 0
        assert github.publish_fixes.await_count == 0
        main._publishing_reports.discard(report_id)
        main._publishing_claim_owners[report_id] = 'stale-map-owner'
        github.publish_fixes = AsyncMock(return_value='abc123')
        row = await run_claimed(job)
        assert row.status == 'succeeded'
        assert report_id not in main._publishing_reports
        assert report_id not in main._publishing_claim_owners
        assert github.publish_fixes.await_count == 1

        # Single-worker Redis exception proceeds local-claim-only (no eval release).
        report_single = _save_report(main, tmp_path, 'durable-locks')
        payload_single = _payload(main, 'durable-locks', report_single,
                                  branch='review/redis-fallback')
        error_redis = FakeLockRedis(set_error=RuntimeError('redis down'))
        monkeypatch.setattr(main, '_active_redis', lambda: error_redis)
        monkeypatch.setattr(main.config, 'workers', 1)
        job_single = store.enqueue(main.PUBLISH_JOB_KIND, payload_single,
                                   subject_id=report_single, scope_key='durable-locks')
        github.publish_fixes = AsyncMock(return_value='abc123')
        row_single = await run_claimed(job_single)
        assert row_single.status == 'succeeded'
        assert not any(call[0] == 'eval' for call in error_redis.calls)
        assert report_single not in main._publishing_reports

        # Multi-worker Redis error defers without executing.
        report_multi = _save_report(main, tmp_path, 'durable-locks')
        payload_multi = _payload(main, 'durable-locks', report_multi,
                                 branch='review/redis-multi')
        monkeypatch.setattr(main.config, 'workers', 2)
        job_multi = store.enqueue(main.PUBLISH_JOB_KIND, payload_multi,
                                  subject_id=report_multi, scope_key='durable-locks')
        github.publish_fixes = AsyncMock(return_value='abc123')
        row_multi = await run_claimed(job_multi)
        assert row_multi.status == 'pending' and row_multi.attempts == 0
        assert github.publish_fixes.await_count == 0
        store.cancel(job_multi.job_id)


@pytest.mark.asyncio
async def test_recovery_loop_scope_filters_loop_errors_and_loop_cancellation(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    monkeypatch.setattr(main, 'JOB_POLL_SECONDS', 0.01)
    monkeypatch.setattr(main.config, 'workers', 1)
    monkeypatch.setattr(main, 'JOB_RETRY_DELAYS', (0, 0, 0))
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-loop',
                   repo_url='https://github.com/example/durable-loop')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        store = main.get_job_store()
        report_id = _save_report(main, tmp_path, 'durable-loop')
        payload = _payload(main, 'durable-loop', report_id, branch='review/scope')
        # Scope filter: worker with other/empty registrations cannot claim.
        scoped = store.enqueue(main.PUBLISH_JOB_KIND, payload, subject_id=report_id,
                               scope_key='unknown-user')
        assert store.claim_next('o1', 120, kinds=(main.PUBLISH_JOB_KIND,),
                                scope_keys=set()) is None
        assert store.claim_next('o1', 120, kinds=(main.PUBLISH_JOB_KIND,),
                                scope_keys={'durable-loop'}) is None
        assert store.claim_next('o1', 120, kinds=(main.PUBLISH_JOB_KIND,),
                                scope_keys={'unknown-user'}) is not None
        store.cancel(scoped.job_id)

        # Loop iteration catches unexpected errors and keeps polling.
        github.publish_fixes = AsyncMock(return_value='abc123')
        block = store.enqueue(main.PUBLISH_JOB_KIND, payload, subject_id=report_id,
                              scope_key='durable-loop')
        original_expire = store.expire_orphans
        calls = {'count': 0}

        def flaky_expire(*args, **kwargs):
            calls['count'] += 1
            if calls['count'] == 1:
                raise RuntimeError('iteration boom')
            return original_expire(*args, **kwargs)

        monkeypatch.setattr(store, 'expire_orphans', flaky_expire)
        loop_task = asyncio.create_task(main._job_worker_loop())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = store.get(block.job_id)
            if row.status == 'succeeded':
                break
            await asyncio.sleep(0.01)
        assert store.get(block.job_id).status == 'succeeded'
        assert calls['count'] >= 2
        assert not loop_task.done()
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
        monkeypatch.setattr(store, 'expire_orphans', original_expire)

        # Loop task cancellation mid-handler defers job pending attempts refunded.
        report_slow = _save_report(main, tmp_path, 'durable-loop')
        payload_slow = _payload(main, 'durable-loop', report_slow, branch='review/slow')
        entered = asyncio.Event()

        async def slow_publish(*args, **kwargs):
            entered.set()
            await asyncio.sleep(60)

        github.publish_fixes = AsyncMock(side_effect=slow_publish)
        slow_job = store.enqueue(main.PUBLISH_JOB_KIND, payload_slow,
                                 subject_id=report_slow, scope_key='durable-loop')
        loop_task = asyncio.create_task(main._job_worker_loop())
        await asyncio.wait_for(entered.wait(), timeout=5)
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
        deferred = store.get(slow_job.job_id)
        assert deferred.status == 'pending' and deferred.attempts == 0
        assert deferred.lease_owner == ''
        store.cancel(slow_job.job_id)


@pytest.mark.asyncio
async def test_recovery_requires_registered_local_scope_for_worker(offline_server,
                                                                   monkeypatch):
    import main
    main, _, _ = offline_server
    store = JobStore(Path(os.environ['AUTOCURE_DATA_ROOT']) / 'data' / 'jobs.db')
    monkeypatch.setattr(main, 'get_job_store', lambda: store)
    monkeypatch.setattr(main, '_run_recovery_job', AsyncMock())
    monkeypatch.setattr(main, 'JOB_POLL_SECONDS', 0.01)
    job = store.enqueue(main.PUBLISH_JOB_KIND, {'report_id': 'x', 'user_id': 'no-local'},
                        subject_id='x', scope_key='no-local')
    main.user_registrations.pop('no-local', None)
    loop_task = asyncio.create_task(main._job_worker_loop())
    await asyncio.sleep(0.05)
    assert store.get(job.job_id).status == 'pending'
    assert main._run_recovery_job.await_count == 0
    loop_task.cancel()
    await asyncio.gather(loop_task, return_exceptions=True)
    store.cancel(job.job_id)


def test_job_context_merge_expected_progress_contract(tmp_path, monkeypatch):
    import main
    clock = [1000.0]
    store = JobStore(tmp_path / 'jobs.db', now=lambda: clock[0])
    job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 1}, subject_id='r1',
                                scope_key='u1', owner='o1', lease_seconds=120)
    assert store.set_progress(job.job_id, 'o1', {'states': [], 'notify_started': True})
    context = main._JobContext(store.get(job.job_id), store)
    states = [{'tree': f'tree-{index}', 'parent': 'p', 'message_sha256': '0' * 64}
              for index in range(10)]
    for state in states:
        assert context.merge_expected(state) is True
    for state in states[-3:]:
        assert context.merge_expected(state) is True
    progress = store.get(job.job_id).progress
    assert progress['states'] == states[-8:]
    assert progress['notify_started'] is True
    monkeypatch.setattr(store, 'set_progress', lambda *args, **kwargs: False)
    assert context.persist_progress({'states': states[-1:], 'notify_started': True}) is False
    assert context.lease_lost is True
    with pytest.raises(PublicationCheckpointError, match='Publication checkpoint failed'):
        context.merge_expected(states[-1])


@pytest.mark.asyncio
async def test_executor_checkpoint_store_error_classified_retryable(tmp_path, monkeypatch):
    import main
    clock = [1000.0]
    store = JobStore(tmp_path / 'jobs.db', now=lambda: clock[0])
    monkeypatch.setattr(main, 'get_job_store', lambda: store)
    monkeypatch.setattr(main, 'JOB_RETRY_DELAYS', (5, 30, 120))
    job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 1}, subject_id='r1',
                                scope_key='u1', owner='o1', lease_seconds=120)
    state = {'tree': 't', 'parent': 'p', 'message_sha256': '0' * 64}

    def broken_progress(*args, **kwargs):
        raise RuntimeError('progress store down')

    monkeypatch.setattr(store, 'set_progress', broken_progress)

    async def checkpoint_payload(payload, *, context):
        context.merge_expected(state)
        return {'status': 'pushed'}

    monkeypatch.setattr(main, '_execute_publication_payload', checkpoint_payload)
    result = await main._execute_claimed_job(job, mode='recovery', route_lock_resources={})
    assert result == {'status': 'failed'}
    row = store.get(job.job_id)
    assert row.status == 'pending' and row.attempts == 1
    assert row.last_error == 'RuntimeError' and row.available_at == 1005.0

    job2 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 2}, subject_id='r2',
                                 scope_key='u1', owner='o2', lease_seconds=120)

    async def checkpoint_error_payload(payload, *, context):
        raise PublicationCheckpointError('checkpoint failed')

    monkeypatch.setattr(main, '_execute_publication_payload',
                        checkpoint_error_payload)
    assert await main._execute_claimed_job(job2, mode='recovery') == {'status': 'failed'}
    row2 = store.get(job2.job_id)
    assert row2.status == 'pending' and row2.attempts == 1
    assert row2.last_error == 'Publication checkpoint failed'
    assert row2.available_at == 1005.0


@pytest.mark.asyncio
async def test_executor_real_checkpoint_persists_progress_and_first_notify_marker(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    broadcasts = []
    monkeypatch.setattr(main.manager, 'broadcast_dashboard',
                        lambda data: _append_async(broadcasts, data))
    email = Mock()
    email.send_generic_email = AsyncMock(return_value=True)
    monkeypatch.setattr(main, 'get_email_service', lambda: email)
    monkeypatch.setattr(main.config.email, 'enable_notifications', True)
    monkeypatch.setattr(main.config.email, 'admin_email', 'to@example.invalid')
    state = {'tree': 't' * 40, 'parent': 'p' * 40,
             'message_sha256': 'a' * 64}
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-checkpoint',
                   repo_url='https://github.com/example/durable-checkpoint')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        report_id = _save_report(main, tmp_path, 'durable-checkpoint')
        payload = _payload(main, 'durable-checkpoint', report_id,
                           branch='review/checkpoint-real')
        store = main.get_job_store()
        job = store.enqueue(main.PUBLISH_JOB_KIND, payload, subject_id=report_id,
                            scope_key='durable-checkpoint')
        claimed = store.claim_job(job.job_id, 'checkpoint-owner', 120)
        assert claimed is not None and claimed.progress == {}
        broadcasts.clear()

        async def fake_publish(*args, **kwargs):
            callback = kwargs.get('on_expected')
            assert callback is not None
            callback(state)
            return 'b' * 40

        with patch.object(github, 'publish_fixes', side_effect=fake_publish):
            result = await main._execute_claimed_job(claimed, mode='live')
        assert result['status'] == 'pushed'
        row = store.get(job.job_id)
        assert row.status == 'succeeded'
        assert row.progress['states'] == [state]
        assert row.progress['notify_started'] is True
        assert len(broadcasts) == 1 and email.send_generic_email.await_count == 1
        report = main.get_report_store().get(report_id)
        assert report.fix_status == 'pushed' and report.branch_name == 'review/checkpoint-real'


@pytest.mark.asyncio
async def test_executor_failure_path_persists_first_run_notify_marker(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    broadcasts = []
    monkeypatch.setattr(main.manager, 'broadcast_dashboard',
                        lambda data: _append_async(broadcasts, data))
    email = Mock()
    email.send_generic_email = AsyncMock(return_value=True)
    monkeypatch.setattr(main, 'get_email_service', lambda: email)
    monkeypatch.setattr(main.config.email, 'enable_notifications', True)
    monkeypatch.setattr(main.config.email, 'admin_email', 'to@example.invalid')
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-failmarker',
                   repo_url='https://github.com/example/durable-failmarker')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        report_id = _save_report(main, tmp_path, 'durable-failmarker')
        payload = _payload(main, 'durable-failmarker', report_id,
                           branch='review/fail-marker')
        store = main.get_job_store()
        job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, payload,
                                    subject_id=report_id,
                                    scope_key='durable-failmarker',
                                    owner='fail-marker-owner', lease_seconds=120)
        broadcasts.clear()
        with patch.object(github, 'publish_fixes', AsyncMock(return_value=None)):
            result = await main._execute_claimed_job(job, mode='recovery')
        assert result['status'] == 'failed'
        row = store.get(job.job_id)
        assert row.status == 'failed' and row.last_error == 'Publication failed'
        assert row.result['status'] == 'failed'
        assert row.progress['notify_started'] is True
        assert len(broadcasts) == 1
        assert broadcasts[0]['fix_status'] == 'failed'
        assert email.send_generic_email.await_count == 0
        assert main.get_report_store().get(report_id).fix_status == 'failed'


@pytest.mark.asyncio
async def test_executor_payload_validation_and_already_pushed_skip(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    monkeypatch.setattr(main, 'JOB_RETRY_DELAYS', (5, 30, 120))
    broadcasts = []
    monkeypatch.setattr(main.manager, 'broadcast_dashboard',
                        lambda data: _append_async(broadcasts, data))
    email = Mock()
    email.send_generic_email = AsyncMock(return_value=True)
    monkeypatch.setattr(main, 'get_email_service', lambda: email)
    monkeypatch.setattr(main.config.email, 'enable_notifications', True)
    monkeypatch.setattr(main.config.email, 'admin_email', 'to@example.invalid')
    valid_fixes = [dict(target_file='processor.py',
                        original_code='return items[index]',
                        suggested_code='return None')]
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-payload',
                   repo_url='https://github.com/example/durable-payload')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        store = main.get_job_store()
        missing_payload = {
            'kind': main.PUBLISH_JOB_KIND, 'user_id': 'missing-service',
            'report_id': None, 'branch_name': 'review/missing',
            'commit_message': 'message', 'base_branch': 'main',
            'registration_target': 'target', 'fixes': valid_fixes,
        }
        job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, missing_payload,
                                    subject_id='', scope_key='missing-service',
                                    owner='missing-owner', lease_seconds=120)
        before = time.time()
        assert await main._execute_claimed_job(job, mode='recovery') == {'status': 'failed'}
        row = store.get(job.job_id)
        assert row.status == 'pending' and row.attempts == 1
        assert row.last_error == 'Registration/checkout not ready'
        assert before + 4 <= row.available_at <= before + 10

        report_mismatch = _save_report(main, tmp_path, 'durable-payload')
        mismatch_payload = _payload(main, 'durable-payload', report_mismatch,
                                    branch='review/mismatch')
        mismatch_payload['base_branch'] = 'other'
        job2 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, mismatch_payload,
                                     subject_id=report_mismatch,
                                     scope_key='durable-payload',
                                     owner='mismatch-owner', lease_seconds=120)
        assert await main._execute_claimed_job(job2, mode='recovery') == {'status': 'failed'}
        row2 = store.get(job2.job_id)
        assert row2.status == 'failed' and row2.attempts == 1
        assert row2.last_error == 'Registration changed before publication'

        report_token = _save_report(main, tmp_path, 'durable-payload')
        token_payload = _payload(main, 'durable-payload', report_token,
                                 branch='review/token')
        registration = main.user_registrations['durable-payload']
        original_token = (registration.repo_token, registration.access_token)
        try:
            registration.repo_token = registration.access_token = 'your_token_here'
            job3 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, token_payload,
                                         subject_id=report_token,
                                         scope_key='durable-payload',
                                         owner='token-owner', lease_seconds=120)
            assert await main._execute_claimed_job(job3, mode='recovery') == {'status': 'failed'}
            row3 = store.get(job3.job_id)
            assert row3.status == 'failed' and row3.attempts == 1
            assert row3.last_error == (
                'Publishing requires a registration token with repository write access.')
        finally:
            registration.repo_token, registration.access_token = original_token

        report_pushed = _save_report(main, tmp_path, 'durable-payload')
        main.get_report_store().update_branch_info(
            report_pushed, 'review/already', '', '', 'pushed')
        pushed_payload = _payload(main, 'durable-payload', report_pushed,
                                  branch='review/already')
        job4 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, pushed_payload,
                                     subject_id=report_pushed,
                                     scope_key='durable-payload',
                                     owner='already-owner', lease_seconds=120)
        broadcasts.clear()
        github.publish_fixes.reset_mock()
        with patch.object(github, 'publish_fixes',
                          AsyncMock(side_effect=AssertionError('git must not run'))):
            result = await main._execute_claimed_job(job4, mode='recovery')
        assert result == {'status': 'already_pushed'}
        row4 = store.get(job4.job_id)
        assert row4.status == 'succeeded'
        assert not row4.progress.get('notify_started')
        assert broadcasts == [] and email.send_generic_email.await_count == 0
        assert github.publish_fixes.await_count == 0
        record4 = main.get_report_store().get(report_pushed)
        assert record4.fix_status == 'pushed' and record4.branch_name == 'review/already'


@pytest.mark.asyncio
async def test_stale_owner_executor_and_runner_cannot_mutate_recovered_state(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    broadcasts = []
    monkeypatch.setattr(main.manager, 'broadcast_dashboard',
                        lambda data: _append_async(broadcasts, data))
    warnings = []
    monkeypatch.setattr(main.logger, 'warning',
                        lambda message, *args, **kwargs: warnings.append(
                            message % args if args else str(message)))
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='durable-stale',
                   repo_url='https://github.com/example/durable-stale')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        store = main.get_job_store()
        report_id = _save_report(main, tmp_path, 'durable-stale')
        payload = _payload(main, 'durable-stale', report_id, branch='review/stale')
        job_a = store.enqueue_claimed(main.PUBLISH_JOB_KIND, payload,
                                      subject_id=report_id, scope_key='durable-stale',
                                      owner='owner-A', lease_seconds=120)
        with sqlite3.connect(store.db_path) as conn:
            conn.execute('UPDATE jobs SET lease_expires_at=? WHERE job_id=?',
                         (time.time() - 1, job_a.job_id))
            conn.commit()
        claimed_b = store.claim_next('owner-B', 120, kinds=(main.PUBLISH_JOB_KIND,),
                                     scope_keys={'durable-stale'})
        assert claimed_b.job_id == job_a.job_id
        assert claimed_b.lease_owner == 'owner-B' and claimed_b.attempts == 2
        state = {'tree': 't' * 40, 'parent': 'p' * 40,
                 'message_sha256': 'a' * 64}

        async def stale_publish(*args, **kwargs):
            callback = kwargs.get('on_expected')
            assert callback is not None
            callback(state)
            return 'c' * 40

        broadcasts.clear()
        with patch.object(github, 'publish_fixes', side_effect=stale_publish):
            result = await main._execute_claimed_job(job_a, mode='recovery',
                                                     route_lock_resources=[])
        assert result == {'status': 'lease_lost'}
        row = store.get(job_a.job_id)
        assert row.status == 'running' and row.lease_owner == 'owner-B'
        assert row.attempts == 2
        assert main.get_report_store().get(report_id).fix_status == 'pending'
        assert broadcasts == []
        assert any('lease lost' in warning for warning in warnings)

        report_pushed = _save_report(main, tmp_path, 'durable-stale')
        main.get_report_store().update_branch_info(
            report_pushed, 'review/recovered', '', '', 'pushed')
        pushed_payload = _payload(main, 'durable-stale', report_pushed,
                                  branch='review/recovered')
        job_a2 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, pushed_payload,
                                       subject_id=report_pushed,
                                       scope_key='durable-stale',
                                       owner='owner-A2', lease_seconds=120)
        with sqlite3.connect(store.db_path) as conn:
            conn.execute('UPDATE jobs SET lease_expires_at=? WHERE job_id=?',
                         (time.time() - 1, job_a2.job_id))
            conn.commit()
        claimed_b2 = store.claim_next('owner-B2', 120, kinds=(main.PUBLISH_JOB_KIND,),
                                      scope_keys={'durable-stale'})
        assert claimed_b2.job_id == job_a2.job_id
        fake = FakeLockRedis()
        key = f'{main.PUBLISH_LOCK_PREFIX}{report_pushed}'
        fake.locks[key] = 'owner-B2'
        main._publishing_reports.add(report_pushed)
        main._publishing_claim_owners[report_pushed] = 'owner-B2'
        warnings.clear()
        with patch.object(github, 'publish_fixes',
                          AsyncMock(side_effect=AssertionError('git must not run'))):
            result2 = await main._execute_claimed_job(job_a2, mode='recovery')
        assert result2 == {'status': 'already_pushed'}
        row2 = store.get(job_a2.job_id)
        assert row2.status == 'running' and row2.lease_owner == 'owner-B2'
        record2 = main.get_report_store().get(report_pushed)
        assert record2.fix_status == 'pushed'
        assert record2.branch_name == 'review/recovered'
        assert any('before completion recorded' in warning for warning in warnings)
        attempted = [False]
        await main._run_claimed_publication_job(
            job_a2.job_id, 'owner-A2', fake, report_pushed, attempted)
        assert attempted == [True]
        assert fake.locks[key] == 'owner-B2'
        assert main._publishing_claim_owners[report_pushed] == 'owner-B2'
        assert main.get_report_store().get(report_pushed).branch_name == 'review/recovered'
        main._publishing_reports.discard(report_pushed)
        main._publishing_claim_owners.pop(report_pushed, None)
        store.cancel(job_a.job_id)
        store.cancel(job_a2.job_id)


@pytest.mark.asyncio
async def test_executor_store_init_lease_loss_and_lost_completion_logs(
        tmp_path, monkeypatch):
    import main
    warnings = []
    monkeypatch.setattr(main.logger, 'warning',
                        lambda message, *args, **kwargs: warnings.append(
                            message % args if args else str(message)))
    monkeypatch.setattr(main, 'get_job_store',
                        lambda: (_ for _ in ()).throw(RuntimeError('store down')))
    fake_job = SimpleNamespace(job_id='j', lease_owner='o', payload={}, progress={})
    assert await main._execute_claimed_job(
        fake_job, mode='recovery', route_lock_resources={}) == {'status': 'failed'}
    assert any('RuntimeError' in warning for warning in warnings)

    clock = [1000.0]
    store = JobStore(tmp_path / 'jobs.db', now=lambda: clock[0])
    monkeypatch.setattr(main, 'get_job_store', lambda: store)
    monkeypatch.setattr(main, 'JOB_HEARTBEAT_SECONDS', 0.01)
    job = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 1}, subject_id='r1',
                                scope_key='u1', owner='o1', lease_seconds=120)

    async def slow_payload(payload, *, context):
        await asyncio.sleep(60)

    real_renew = store.renew_lease
    monkeypatch.setattr(store, 'renew_lease', lambda *args, **kwargs: False)
    monkeypatch.setattr(main, '_execute_publication_payload', slow_payload)
    assert await main._execute_claimed_job(job, mode='recovery') == {'status': 'lease_lost'}
    assert any('heartbeat lost ownership' in warning for warning in warnings)
    monkeypatch.setattr(store, 'renew_lease', real_renew)

    monkeypatch.setattr(main, 'JOB_HEARTBEAT_SECONDS', 30)
    job2 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 2}, subject_id='r2',
                                 scope_key='u1', owner='o2', lease_seconds=120)

    async def pushed_payload(payload, *, context):
        return {'status': 'pushed', 'branch_url': '', 'compare_url': ''}

    monkeypatch.setattr(main, '_execute_publication_payload', pushed_payload)
    monkeypatch.setattr(store, 'complete', lambda *args, **kwargs: False)
    result = await main._execute_claimed_job(job2, mode='recovery')
    assert result['status'] == 'pushed'
    assert any('before completion recorded' in warning for warning in warnings)

    job3 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 3}, subject_id='r3',
                                 scope_key='u1', owner='o3', lease_seconds=120)

    async def failing_payload(payload, *, context):
        raise main.JobError('bad payload', retryable=False)

    monkeypatch.setattr(main, '_execute_publication_payload', failing_payload)
    monkeypatch.setattr(store, 'fail', lambda *args, **kwargs: '')
    assert await main._execute_claimed_job(job3, mode='recovery') == {'status': 'failed'}
    assert any('before failure recorded' in warning for warning in warnings)
    monkeypatch.undo()

    job4 = store.enqueue_claimed(main.PUBLISH_JOB_KIND, {'a': 4}, subject_id='r4',
                                 scope_key='u1', owner='o4', lease_seconds=120)

    async def cancelled_payload(payload, *, context):
        raise asyncio.CancelledError

    warnings.clear()
    monkeypatch.setattr(main.logger, 'warning',
                        lambda message, *args, **kwargs: warnings.append(
                            message % args if args else str(message)))
    monkeypatch.setattr(main, 'get_job_store', lambda: store)
    monkeypatch.setattr(main, '_execute_publication_payload', cancelled_payload)
    assert await main._execute_claimed_job(job4, mode='recovery') == {'status': 'cancelled'}
    assert any('handler cancelled' in warning for warning in warnings)


@pytest.mark.asyncio
async def test_worker_loop_honors_configured_orphan_age(tmp_path, monkeypatch):
    import main
    clock = [1000.0]
    store = JobStore(tmp_path / 'jobs.db', now=lambda: clock[0])
    job = store.enqueue(main.PUBLISH_JOB_KIND, {'a': 1}, subject_id='', scope_key='u')
    clock[0] += 86401.0
    monkeypatch.setattr(main, 'get_job_store', lambda: store)
    monkeypatch.setattr(main, 'user_registrations', {'u': object()})
    monkeypatch.setattr(main, 'JOB_ORPHAN_SECONDS', 200000)
    monkeypatch.setattr(main, 'JOB_POLL_SECONDS', 0.01)
    seen = []
    ran = asyncio.Event()

    async def fake_recovery(claimed):
        seen.append(claimed.job_id)
        ran.set()

    monkeypatch.setattr(main, '_run_recovery_job', fake_recovery)
    loop_task = asyncio.create_task(main._job_worker_loop())
    try:
        await asyncio.wait_for(ran.wait(), timeout=5)
        row = store.get(job.job_id)
        assert seen == [job.job_id]
        assert row.status == 'running'
        assert row.last_error != 'Publication job expired'
    finally:
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
        store.cancel(job.job_id)


@pytest.mark.asyncio
async def test_cancelled_slow_push_racing_recovery_publishes_once(
        offline_server, git_fixture, tmp_path, monkeypatch):
    import main
    from services import github_service
    main, github, _ = offline_server
    work, origin = git_fixture
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    monkeypatch.setattr(main.config.email, 'enable_notifications', False)
    broadcasts = []
    monkeypatch.setattr(main.manager, 'broadcast_dashboard',
                        lambda data: _append_async(broadcasts, data))
    user_id = 'durable-race'
    branch = 'review/race-recovery'
    payload = None
    report_id = None
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id=user_id, repo_url=origin.as_uri(),
                   repo_token='offline-placeholder')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        report_id = _save_report(main, tmp_path, user_id)
        payload = _payload(main, user_id, report_id, branch=branch)
        real_service = _service(work, origin)
        real_service.repos[user_id] = RepositoryInfo(
            user_id=user_id, repo_url=origin.as_uri(), base_branch='main',
            local_path=str(work), current_branch='main')
        monkeypatch.setattr(github, 'publish_fixes', real_service.publish_fixes)
        real_run = github_service._run_git
        push_lock = threading.Lock()
        push_calls = [0]
        old_started = threading.Event()
        release_old = threading.Event()
        old_finished = threading.Event()

        def racing_git(*args, **options):
            if args and args[0] == 'push':
                with push_lock:
                    push_calls[0] += 1
                    number = push_calls[0]
                if number == 1:
                    old_started.set()
                    if not release_old.wait(15):
                        raise RuntimeError('old push was not released')
                    try:
                        return real_run(*args, **options)
                    finally:
                        old_finished.set()
                if number == 2:
                    release_old.set()
                    if not old_finished.wait(15):
                        raise RuntimeError('old push did not finish')
                    return real_run(*args, **options)
            return real_run(*args, **options)

        monkeypatch.setattr(github_service, '_run_git', racing_git)
        store = main.get_job_store()
        job_a = store.enqueue_claimed(main.PUBLISH_JOB_KIND, payload,
                                      subject_id=report_id, scope_key=user_id,
                                      owner='owner-A', lease_seconds=120)
        broadcasts.clear()
        task_a = asyncio.create_task(main._execute_claimed_job(job_a, mode='live'))
        try:
            assert await asyncio.wait_for(
                asyncio.to_thread(old_started.wait, 10), timeout=15) is True
            task_a.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task_a
            deferred = store.get(job_a.job_id)
            assert deferred.status == 'pending' and deferred.attempts == 0
            assert deferred.progress.get('states')
            job_b = store.claim_next('owner-B', 120,
                                     kinds=(main.PUBLISH_JOB_KIND,),
                                     scope_keys={user_id})
            assert job_b is not None and job_b.job_id == job_a.job_id
            assert job_b.lease_owner == 'owner-B' and job_b.attempts == 1
            result_b = await asyncio.wait_for(
                main._execute_claimed_job(job_b, mode='recovery'), timeout=20)
            assert result_b['status'] == 'pushed'
            assert push_calls[0] == 2
            done = store.get(job_a.job_id)
            assert done.status == 'succeeded'
            assert done.result['status'] == 'pushed'
            branch_sha = _git(origin, 'rev-parse', f'refs/heads/{branch}')
            assert len(branch_sha) == 40
            record = main.get_report_store().get(report_id)
            assert record.fix_status == 'pushed' and record.branch_name == branch
            fix_events = [data for data in broadcasts if data.get('type') == 'fix']
            assert len(fix_events) == 1
            assert fix_events[0]['fix_status'] == 'pushed'
        finally:
            release_old.set()
            if not task_a.done():
                task_a.cancel()
                await asyncio.gather(task_a, return_exceptions=True)
            remaining = store.get(job_a.job_id)
            if remaining and remaining.status in ('pending', 'running'):
                store.cancel(job_a.job_id)
