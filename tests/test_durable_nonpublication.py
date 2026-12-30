"""H8 durable non-publication job contracts."""

import asyncio
import hashlib
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from database import job_store as job_store_module
from database import report_store as report_store_module
from database.job_store import JobStore, PgJobStore
from database.report_store import ReportStore, save_html_report, validate_report_id
from services.github_service import GitHubService
from utils import cache as cache_module
from utils.models import (
    CodeReviewResult, DetectedError, ErrorSeverity, LogEntry, PRInfo,
    RepositoryInfo, UserRegistration,
)


SECRET_REG_TOKEN = 'ghp_registration_secret_123'
SECRET_ACCESS_TOKEN = 'ghp_access_secret_456'
SECRET_EMAIL = 'private-registration@example.invalid'
SECRET_NOTIFY = 'notify-registration@example.invalid'
SECRET_SESSION_TOKEN = 'session_marker_' + 'h8_secret'


@pytest.fixture
def h8env(offline_server, tmp_path, monkeypatch):
    import main
    main, github, repo = offline_server
    store = JobStore(tmp_path / 'jobs.db')
    monkeypatch.setattr(main, 'get_job_store', lambda: store)
    uids = []

    def add_registration(uid='h8svc', **overrides):
        data = dict(
            user_id=uid,
            repo_url='https://github.com/example/repo',
            base_branch='main',
            repo_token=SECRET_REG_TOKEN,
            access_token=SECRET_ACCESS_TOKEN,
            email=SECRET_EMAIL,
            notification_email=SECRET_NOTIFY,
            created_at='2026-01-01T10:00:00+00:00',
        )
        data.update(overrides)
        reg = UserRegistration(**data)
        main.user_registrations[uid] = reg
        uids.append(uid)
        return reg

    yield SimpleNamespace(main=main, github=github, repo=repo, store=store,
                          add_registration=add_registration, uids=uids)

    for uid in uids:
        main.user_registrations.pop(uid, None)
        main.user_repos.pop(uid, None)
        main._registration_owners.pop(uid, None)
        main._checkout_attach_failures.pop(uid, None)
        main._checkout_attach_requests.pop(uid, None)
        task = main._checkout_attachment_tasks.pop(uid, None)
        if task is not None and not task.done():
            task.cancel()
        main.manager.log_buffers.pop(uid, None)
        main.manager._has_errors.pop(uid, None)


def _payload_for(env, kind, reg, extra):
    raw = {
        'user_id': reg.user_id,
        'registration_target': env.main._job_registration_target(reg),
    }
    raw.update(extra)
    return env.main._normalize_job_payload(kind, raw, truncate=True)


def _enqueue(env, kind, raw_payload, *, uid, owner='claim-owner',
             idempotency_key=None, max_attempts=None):
    import main
    payload = main._normalize_job_payload(kind, raw_payload, truncate=True)
    return env.store.enqueue_claimed(
        kind, payload,
        subject_id=main._job_subject_id(kind, payload),
        scope_key=uid, idempotency_key=idempotency_key,
        owner=owner, lease_seconds=main.JOB_LEASE_SECONDS,
        max_attempts=max_attempts or main._job_max_attempts(kind))


def _actionable_entry(uid='h8svc', message='boom', **extra):
    data = dict(level='ERROR', user_id=uid, message=message,
                source_file='processor.py', line_number=12)
    data.update(extra)
    return LogEntry.model_validate(data)


def _review_result(pr_info, score=86.0):
    return CodeReviewResult(
        pr_info=pr_info,
        overall_score=score,
        overall_assessment='comment',
        summary='Looks fine for review',
        approved=True,
        comments=[],
    )


def _sample_payload(env, kind, reg, tmp_path):
    import main
    if kind == main.ANALYSIS_JOB_KIND:
        return _payload_for(env, kind, reg, {
            'log_entry': _actionable_entry(reg.user_id).model_dump(mode='json')})
    if kind == main.REVIEW_BRANCH_JOB_KIND:
        return _payload_for(env, kind, reg, {
            'branch': 'feature/worker', 'base_branch': 'main'})
    if kind == main.REVIEW_PR_JOB_KIND:
        pr = PRInfo(pr_id='worker-pr', pr_number=21, title='Worker PR',
                    description='worker', source_branch='feature',
                    target_branch='main', author='dev', repo_url=reg.repo_url)
        return _payload_for(env, kind, reg, {'pr': pr.model_dump(mode='json')})
    if kind == main.REVIEW_COMMIT_JOB_KIND:
        return _payload_for(env, kind, reg, {
            'repo_url': reg.repo_url, 'ref': 'refs/heads/main',
            'before_sha': 'b' * 40, 'commit_sha': 'a' * 40,
            'commit_message': 'worker commit', 'author': 'dev'})
    if kind == main.CHECKOUT_ATTACH_JOB_KIND:
        return _payload_for(env, kind, reg, {
            'reason': 'register', 'broadcast': False})
    return _payload_for(env, kind, reg, {'reason': 'periodic'})


async def _wait_until(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError('condition not met before timeout')


# ---------------------------------------------------------------------------
# Store scope/orphan contracts


def test_job_store_scope_filter_and_orphan_errors(tmp_path):
    import main
    clock = [1000.0]
    store = JobStore(tmp_path / 'jobs.db', now=lambda: clock[0])
    kinds = main.DURABLE_JOB_KINDS

    empty_analysis = store.enqueue(main.ANALYSIS_JOB_KIND, {'a': 1})
    clock[0] += 1.0
    scoped_review = store.enqueue(
        main.REVIEW_BRANCH_JOB_KIND, {'a': 1}, scope_key='u1')
    clock[0] += 1.0
    pub_empty = store.enqueue(
        main.PUBLISH_JOB_KIND, {'report_id': 'r'}, scope_key='')
    clock[0] += 1.0
    pub_other = store.enqueue(
        main.PUBLISH_JOB_KIND, {'report_id': 'r2'}, scope_key='u2')

    # Empty scope is claimable for unregistered non-publication analysis,
    # even when the worker has registration keys loaded.
    claimed = store.claim_next('o1', 120, kinds=kinds, scope_keys={'u1'})
    assert claimed.job_id == empty_analysis.job_id
    claimed = store.claim_next('o2', 120, kinds=kinds, scope_keys={'u1'})
    assert claimed.job_id == scoped_review.job_id
    assert store.claim_next('o3', 120, kinds=kinds,
                            scope_keys={'u1'}) is None
    # Publication with empty scope is never claimable, including scope_keys={''}.
    assert store.claim_next('o4', 120, kinds=(main.PUBLISH_JOB_KIND,),
                            scope_keys={''}) is None
    assert store.claim_next('o5', 120, kinds=(main.PUBLISH_JOB_KIND,),
                            scope_keys={'u1'}) is None
    claimed_pub = store.claim_next('o6', 120, kinds=(main.PUBLISH_JOB_KIND,),
                                   scope_keys={'u1', 'u2'})
    assert claimed_pub.job_id == pub_other.job_id

    # A fresh pending scoped non-publication job is not claimable with
    # wrong/empty keys, but is claimable with its own registration key.
    scoped_pending = store.enqueue(
        main.REVIEW_BRANCH_JOB_KIND, {'a': 2}, scope_key='u1')
    assert store.claim_next('o7', 120, kinds=kinds,
                            scope_keys={'other'}) is None
    assert store.claim_next('o8', 120, kinds=kinds,
                            scope_keys=set()) is None
    claimed_scoped = store.claim_next('o9', 120, kinds=kinds,
                                      scope_keys={'u1'})
    assert claimed_scoped.job_id == scoped_pending.job_id

    # Orphan expiry differs for publication vs other kinds.
    clock[0] += 100.0
    with sqlite3.connect(store.db_path) as conn:
        conn.execute('UPDATE jobs SET updated_at = ? WHERE job_id IN (?, ?)',
                     (clock[0] - 90000.0, pub_empty.job_id,
                      empty_analysis.job_id))
        conn.commit()
    assert store.expire_orphans(max_age_seconds=86400) == 2
    assert store.get(pub_empty.job_id).last_error == 'Publication job expired'
    assert store.get(empty_analysis.job_id).last_error == 'Job expired'


def test_pg_job_store_scope_and_orphan_sql(monkeypatch):
    shared = SimpleNamespace(executed=[], rows=[], counts={})

    def add(*, row=None, rowcount=0):
        shared.rows.append((row, rowcount))

    class Cursor:
        def __init__(self):
            self.row = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=()):
            shared.executed.append((sql, list(params)))
            self.row, self.rowcount = shared.rows.pop(0) if shared.rows else (None, 0)

        def fetchone(self):
            return self.row

        def fetchall(self):
            return []

    class Connection:
        autocommit = False

        def cursor(self, *args, **kwargs):
            return Cursor()

        def commit(self):
            shared.counts['commit'] = shared.counts.get('commit', 0) + 1

        def rollback(self):
            shared.counts['rollback'] = shared.counts.get('rollback', 0) + 1

        def close(self):
            pass

    monkeypatch.setattr(job_store_module.psycopg2, 'connect',
                        lambda **kwargs: Connection())
    store = object.__new__(PgJobStore)
    store._connection = dict(host='h', port=1, dbname='d', user='u', password='p')
    store._now = lambda: 1000.0

    shared.rows.append((None, 1))
    store.expire_orphans()
    orphan_sql, orphan_params = shared.executed[0]
    assert "CASE WHEN kind='publish_review'" in orphan_sql
    assert orphan_params == ['Publication job expired', 'Job expired',
                             1000.0, 1000.0, -85400.0]

    shared.executed.clear()
    shared.rows.append((None, 0))  # exhausted cleanup
    shared.rows.append(({
        'job_id': 'j1', 'kind': 'review_branch', 'subject_id': '',
        'scope_key': 'u1', 'idempotency_key': None, 'payload_json': '{}',
        'progress_json': '{}', 'status': 'running', 'attempts': 1,
        'max_attempts': 3, 'available_at': 1000.0, 'lease_owner': 'o',
        'lease_expires_at': 1120.0, 'last_error': '', 'result_json': '{}',
        'created_at': 1000.0, 'updated_at': 1000.0, 'finished_at': None,
    }, 1))
    claimed = store.claim_next('o', 120, kinds=('publish_review',),
                               scope_keys={'u1'})
    assert claimed.job_id == 'j1'
    claim_sql, claim_params = shared.executed[1]
    assert "(kind != 'publish_review' AND scope_key = '')" in claim_sql
    assert "scope_key != '' AND scope_key IN (%s)" in claim_sql
    assert claim_params == ['o', 1120.0, 1000.0, 1000.0, 1000.0,
                            'publish_review', 'u1']


# ---------------------------------------------------------------------------
# Report store explicit/deterministic IDs


def test_report_store_explicit_report_id_and_save_idempotency(tmp_path, monkeypatch):
    store = ReportStore(tmp_path / 'reports.db')
    monkeypatch.setattr(report_store_module, '_store', store)
    report_id = 'a1b2c3d4e5f6'
    assert validate_report_id(report_id) == report_id
    assert len(validate_report_id(None)) == 12
    for bad in ('not-an-id', 'A1B2C3D4E5F6', 'a1b2c3d4e5f', 'a1b2c3d4e5f6a'):
        with pytest.raises(ValueError, match='Invalid report ID'):
            validate_report_id(bad)

    bad_path = tmp_path / 'bad-id.html'
    with pytest.raises(ValueError, match='Invalid report ID'):
        save_html_report(bad_path, '<h1>bad</h1>', report_id='bad',
                         report_type='analysis', user_id='u1', error_type='E')
    assert not bad_path.exists()

    path = tmp_path / 'one.html'
    saved = save_html_report(
        path, '<h1>one</h1>', report_id=report_id,
        report_type='analysis', user_id='u1', error_type='E')
    assert saved == report_id
    assert store.get(report_id).file_path == str(path)
    first_bytes = path.read_bytes()

    # Existing matching row returns the ID without writing another file.
    same = save_html_report(
        tmp_path / 'two.html', '<h1>two</h1>', report_id=report_id,
        report_type='analysis', user_id='u1', error_type='E')
    assert same == report_id
    assert not (tmp_path / 'two.html').exists()
    assert path.read_bytes() == first_bytes

    # Ownership/type conflicts are rejected before writing.
    with pytest.raises(ValueError, match='Report ID conflict'):
        save_html_report(tmp_path / 'three.html', '<h1>three</h1>',
                         report_id=report_id, report_type='analysis',
                         user_id='u2', error_type='E')
    assert not (tmp_path / 'three.html').exists()
    with pytest.raises(ValueError, match='Report ID conflict'):
        save_html_report(tmp_path / 'four.html', '<h1>four</h1>',
                         report_id=report_id, report_type='review',
                         user_id='u1', error_type='E')
    assert not (tmp_path / 'four.html').exists()
    with pytest.raises(ValueError, match='Report ID conflict'):
        save_html_report(tmp_path / 'empty_type.html', '<h1>empty</h1>',
                         report_id=report_id, report_type='', user_id='u1',
                         error_type='E')
    assert not (tmp_path / 'empty_type.html').exists()

    # Failed insert removes the newly written file, but preserves original
    # exception when follow-up lookup fails.
    failing_path = tmp_path / 'failing.html'
    original_insert = store.insert

    def fail_insert(*args, **kwargs):
        raise RuntimeError('insert failed')

    monkeypatch.setattr(store, 'insert', fail_insert)
    with pytest.raises(RuntimeError, match='insert failed'):
        save_html_report(failing_path, '<h1>fail</h1>',
                         report_id='111122223333', report_type='analysis',
                         user_id='u1', error_type='E')
    assert not failing_path.exists()

    # Failed insert races with a concurrent writer: unlink our file and return
    # the existing matching row, or raise conflict for a mismatched row.
    race_path = tmp_path / 'race.html'
    race_winner = tmp_path / 'race-winner.html'
    race_winner.write_text('winner', encoding='utf-8')

    def racing_insert(*args, **kwargs):
        original_insert(
            str(race_winner), race_winner.name, report_type='analysis',
            user_id='u1', error_type='E', report_id=kwargs['report_id'])
        raise RuntimeError('unique conflict')

    monkeypatch.setattr(store, 'insert', racing_insert)
    assert save_html_report(
        race_path, '<h1>race</h1>', report_id='555566667777',
        report_type='analysis', user_id='u1', error_type='E') == '555566667777'
    assert not race_path.exists()
    assert store.get('555566667777').file_path == str(race_winner)

    race_conflict_path = tmp_path / 'race-conflict.html'
    race_other_path = tmp_path / 'race-other.html'

    def racing_conflict_insert(*args, **kwargs):
        original_insert(
            str(race_other_path), race_other_path.name,
            report_type='analysis', user_id='other', error_type='E',
            report_id=kwargs['report_id'])
        raise RuntimeError('unique conflict')

    monkeypatch.setattr(store, 'insert', racing_conflict_insert)
    with pytest.raises(ValueError, match='Report ID conflict'):
        save_html_report(
            race_conflict_path, '<h1>race</h1>', report_id='666677778888',
            report_type='analysis', user_id='u1', error_type='E')
    assert not race_conflict_path.exists()

    # Process crash between fsync and insert may leave an orphan file; no row.
    orphan_path = tmp_path / 'orphan.html'

    def crash_insert(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(store, 'insert', crash_insert)
    with pytest.raises(KeyboardInterrupt):
        save_html_report(
            orphan_path, '<h1>orphan</h1>', report_id='777788889999',
            report_type='analysis', user_id='u1', error_type='E')
    assert orphan_path.exists()
    assert store.get('777788889999') is None

    monkeypatch.setattr(store, 'insert', original_insert)
    get_original = store.get

    def fail_second_get(rid):
        raise RuntimeError('lookup failed')

    calls = {'n': 0}

    def get_then_fail(rid):
        calls['n'] += 1
        if calls['n'] > 1:
            raise RuntimeError('lookup failed')
        return get_original(rid)

    monkeypatch.setattr(store, 'get', get_then_fail)
    monkeypatch.setattr(store, 'insert', fail_insert)
    with pytest.raises(RuntimeError, match='insert failed'):
        save_html_report(tmp_path / 'lookup_fail.html', '<h1>x</h1>',
                         report_id='444455556666', report_type='analysis',
                         user_id='u1', error_type='E')
    assert not (tmp_path / 'lookup_fail.html').exists()


def test_pg_report_store_rejects_invalid_report_id_before_connection(monkeypatch):
    # Invalid IDs fail before any SQLite/PostgreSQL connection is opened.
    sqlite_reports = object.__new__(ReportStore)
    with pytest.raises(ValueError, match='Invalid report ID'):
        sqlite_reports.insert('f', 'f.html', report_id='bad')
    from database import pg_report_store as pg_report_module
    from database.pg_report_store import PgReportStore
    pg_reports = object.__new__(PgReportStore)
    with pytest.raises(ValueError, match='Invalid report ID'):
        pg_reports.insert('f', 'f.html', report_id='bad')

    statements = []
    params = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, values=None):
            statements.append(sql)
            params.append(values)

    class Connection:
        autocommit = False

        def cursor(self, *args, **kwargs):
            return Cursor()

        def close(self):
            pass

    monkeypatch.setattr(pg_report_module.psycopg2, 'connect',
                        lambda **kwargs: Connection())
    pg_reports._connection = dict(host='h', port=1, dbname='d', user='u',
                                  password='p')
    explicit_id = 'abcdef123456'
    assert pg_reports.insert(
        'f.html', 'f.html', report_type='review', user_id='u1',
        report_id=explicit_id) == explicit_id
    insert_at = next(i for i, sql in enumerate(statements)
                     if 'INSERT INTO' in sql)
    assert explicit_id in params[insert_at]
    assert params[insert_at][0] == explicit_id


# ---------------------------------------------------------------------------
# Payload normalization and analysis handler contracts


def test_payload_normalization_strict_and_trigger_bounds(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('norm')
    target = main._job_registration_target(reg)

    with pytest.raises(ValueError, match='Invalid job payload'):
        main._normalize_job_payload(main.ANALYSIS_JOB_KIND, {
            'user_id': reg.user_id,
            'log_entry': _actionable_entry(reg.user_id).model_dump(mode='json'),
        }, truncate=True)

    with pytest.raises(ValueError, match='Invalid job payload'):
        main._normalize_job_payload(main.REVIEW_BRANCH_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'branch': 'x' * 256, 'base_branch': 'main'}, truncate=True)
    with pytest.raises(ValueError, match='Invalid job payload'):
        main._normalize_job_payload(main.REVIEW_BRANCH_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'branch': 'x' * 256, 'base_branch': 'main'}, truncate=False)

    pr = PRInfo(pr_id='p', pr_number=7, title='t', description='d',
                source_branch='f', target_branch='main', author='a',
                repo_url=reg.repo_url)
    pr_payload = main._normalize_job_payload(main.REVIEW_PR_JOB_KIND, {
        'user_id': reg.user_id, 'registration_target': target,
        'pr': pr.model_dump(mode='json')}, truncate=True)
    assert pr_payload['pr']['pr_number'] == 7
    long_pr = pr.model_dump(mode='json')
    long_pr['title'] = 'T' * 800
    normalized = main._normalize_job_payload(main.REVIEW_PR_JOB_KIND, {
        'user_id': reg.user_id, 'registration_target': target,
        'pr': long_pr}, truncate=True)
    assert len(normalized['pr']['title']) == 500
    cjk_pr = pr.model_dump(mode='json')
    cjk_pr['title'] = '漢' * 501
    normalized_cjk = main._normalize_job_payload(main.REVIEW_PR_JOB_KIND, {
        'user_id': reg.user_id, 'registration_target': target,
        'pr': cjk_pr}, truncate=True)
    assert normalized_cjk['pr']['title'] == '漢' * 500
    with pytest.raises(ValueError, match='Invalid job payload'):
        main._normalize_job_payload(main.REVIEW_PR_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'pr': cjk_pr}, truncate=False)
    no_created = pr.model_dump(mode='json')
    no_created.pop('created_at', None)
    assert main._normalize_job_payload(main.REVIEW_PR_JOB_KIND, {
        'user_id': reg.user_id, 'registration_target': target,
        'pr': no_created}, truncate=True)['pr']['created_at']
    with pytest.raises(ValueError, match='Invalid job payload'):
        main._normalize_job_payload(main.REVIEW_PR_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'pr': no_created}, truncate=False)
    with pytest.raises(ValueError, match='Invalid job payload'):
        main._normalize_job_payload(main.REVIEW_PR_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'pr': dict(long_pr, pr_number=2**63)}, truncate=True)
    with pytest.raises(ValueError, match='Invalid job payload'):
        main._normalize_job_payload(main.REVIEW_PR_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'pr': dict(long_pr, title='T' * 501)}, truncate=False)

    commit = main._normalize_job_payload(main.REVIEW_COMMIT_JOB_KIND, {
        'user_id': reg.user_id, 'registration_target': target,
        'repo_url': 'https://github.com/example/repo', 'ref': 'refs/heads/main',
        'before_sha': 'b' * 500, 'commit_sha': 'a' * 40,
        'commit_message': 'm' * 12000, 'author': 'x' * 3000,
    }, truncate=True)
    assert len(commit['commit_message']) == 10000
    assert len(commit['before_sha']) == 128
    assert len(commit['author']) == 2048
    cjk_commit = main._normalize_job_payload(main.REVIEW_COMMIT_JOB_KIND, {
        'user_id': reg.user_id, 'registration_target': target,
        'repo_url': 'https://github.com/example/repo', 'ref': 'refs/heads/main',
        'before_sha': 'b' * 500, 'commit_sha': 'a' * 40,
        'commit_message': '漢' * 12000, 'author': '漢' * 3000,
    }, truncate=True)
    assert cjk_commit['commit_message'] == '漢' * 10000
    assert cjk_commit['author'] == '漢' * 2048
    with pytest.raises(ValueError, match='Invalid job payload'):
        main._normalize_job_payload(main.REVIEW_COMMIT_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'repo_url': 'https://github.com/example/repo', 'ref': 'main',
            'commit_sha': 'a' * 129, 'commit_message': 'msg'}, truncate=True)
    with pytest.raises(main.JobError, match='Invalid job payload'):
        main._normalize_stored_job_payload(main.REVIEW_COMMIT_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'repo_url': 'https://github.com/example/repo', 'ref': 'main',
            'before_sha': 5, 'commit_sha': 'a' * 40,
            'commit_message': 'msg', 'author': ''})
    monkeypatch.setattr(main.config, 'max_request_bytes', 100)
    with pytest.raises(ValueError, match='Job payload exceeds limits'):
        main._normalize_job_payload(main.REVIEW_BRANCH_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'branch': 'b' * 255, 'base_branch': 'm' * 255}, truncate=True)
    with pytest.raises(main.JobError, match='Job payload exceeds limits'):
        main._normalize_stored_job_payload(main.REVIEW_BRANCH_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'branch': 'b' * 255, 'base_branch': 'm' * 255})
    monkeypatch.setattr(main.config, 'max_request_bytes', 300)
    with pytest.raises(main.JobError, match='Job payload exceeds limits'):
        main._normalize_stored_job_payload(main.REVIEW_BRANCH_JOB_KIND, {
            'user_id': reg.user_id, 'registration_target': target,
            'branch': 'b', 'base_branch': 'main', 'unknown': 'x' * 1000})


def test_job_report_id_matches_sha256_formula():
    import main
    job_id = 'independent-job-id-123456'
    assert main._job_report_id(SimpleNamespace(job_id=job_id)) == (
        hashlib.sha256(job_id.encode('utf-8')).hexdigest()[:12])
    assert main._job_report_id(SimpleNamespace(job_id='another-job')) == (
        hashlib.sha256(b'another-job').hexdigest()[:12])


@pytest.mark.asyncio
async def test_analysis_handler_resume_conflict_and_failed_outcome(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('analysis')
    log = _actionable_entry(reg.user_id)
    payload = _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg, {
        'log_entry': log.model_dump(mode='json')})
    job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND, payload, scope_key=reg.user_id,
        owner='a1', lease_seconds=120)
    report_id = main._job_report_id(job)
    main.get_report_store().insert(
        'f', 'f.html', report_type='analysis', user_id=reg.user_id,
        report_id=report_id)
    analyze = AsyncMock(return_value={'status': 'completed', 'report_id': 'x'})
    monkeypatch.setattr(main, 'analyze_error', analyze)
    result = await main._execute_analysis_payload(
        job, context=main._JobContext(job, h8env.store))
    assert result == {'status': 'completed', 'report_id': report_id,
                      'resumed': True}
    analyze.assert_not_awaited()

    # Wrong owner/type on deterministic report ID is a terminal conflict.
    other = h8env.add_registration('analysis2')
    job2 = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND, _payload_for(h8env, main.ANALYSIS_JOB_KIND,
                                             other, {'log_entry': log.model_dump(mode='json')}),
        scope_key=other.user_id, owner='a2', lease_seconds=120)
    main.get_report_store().insert(
        'f2', 'f2.html', report_type='review', user_id=other.user_id,
        report_id=main._job_report_id(job2))
    outcome = await main._execute_claimed_job(job2, mode='recovery')
    assert outcome == {'status': 'failed'}
    row = h8env.store.get(job2.job_id)
    assert row.status == 'failed' and row.last_error == 'Report ID conflict'

    # Failed analyze_error that persists a matching report late resumes
    # completed without retrying or raising.
    reg3 = h8env.add_registration('analysis3')
    job3 = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg3,
                     {'log_entry': _actionable_entry(reg3.user_id).model_dump(mode='json')}),
        scope_key=reg3.user_id, owner='a3', lease_seconds=120)

    async def failed_after_saving_report(*args, **kwargs):
        assert kwargs.get('report_id') == main._job_report_id(job3)
        main.get_report_store().insert(
            'f3', 'f3.html', report_type='analysis', user_id=reg3.user_id,
            report_id=main._job_report_id(job3))
        return {'status': 'failed', 'retryable': True}

    monkeypatch.setattr(main, 'analyze_error', failed_after_saving_report)
    assert await main._execute_analysis_payload(
        job3, context=main._JobContext(job3, h8env.store)) == {
            'status': 'completed', 'report_id': main._job_report_id(job3),
            'resumed': True}


@pytest.mark.asyncio
async def test_analysis_handler_non_dict_and_failure_contracts(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('analysis-fail')
    log = _actionable_entry(reg.user_id)
    payload = _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg, {
        'log_entry': log.model_dump(mode='json')})
    job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND, payload, scope_key=reg.user_id,
        owner='f1', lease_seconds=120)
    monkeypatch.setattr(main, 'analyze_error', AsyncMock(return_value=None))
    # None and a non-dict AsyncMock outcome both become skipped analysis_no_result.
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'skipped', 'reason': 'analysis_no_result'}
    assert h8env.store.get(job.job_id).status == 'succeeded'
    assert h8env.store.get(job.job_id).result == {
        'status': 'skipped', 'reason': 'analysis_no_result'}

    reg1b = h8env.add_registration('analysis-fail-nondict')
    job1b = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg1b,
                     {'log_entry': _actionable_entry(reg1b.user_id).model_dump(mode='json')}),
        scope_key=reg1b.user_id, owner='f1b', lease_seconds=120)
    monkeypatch.setattr(main, 'analyze_error',
                        AsyncMock(return_value=['not-a-dict']))
    assert await main._execute_claimed_job(job1b, mode='recovery') == {
        'status': 'skipped', 'reason': 'analysis_no_result'}
    assert h8env.store.get(job1b.job_id).result == {
        'status': 'skipped', 'reason': 'analysis_no_result'}

    reg2 = h8env.add_registration('analysis-fail2')
    job2 = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg2,
                     {'log_entry': _actionable_entry(reg2.user_id).model_dump(mode='json')}),
        scope_key=reg2.user_id, owner='f2', lease_seconds=120)
    monkeypatch.setattr(main, 'analyze_error',
                        AsyncMock(return_value={'status': 'failed', 'retryable': True}))
    assert await main._execute_claimed_job(job2, mode='recovery') == {
        'status': 'failed'}
    row = h8env.store.get(job2.job_id)
    assert row.status == 'pending' and row.last_error == 'Analysis failed'
    assert row.attempts == 1

    reg3 = h8env.add_registration('analysis-fail3')
    job3 = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg3,
                     {'log_entry': _actionable_entry(reg3.user_id).model_dump(mode='json')}),
        scope_key=reg3.user_id, owner='f3', lease_seconds=120,
        max_attempts=1)
    assert await main._execute_claimed_job(job3, mode='recovery') == {
        'status': 'failed'}
    row3 = h8env.store.get(job3.job_id)
    assert row3.status == 'failed' and row3.last_error == 'Analysis failed'


@pytest.mark.asyncio
async def test_analyze_error_static_failure_and_non_repo_outcome(
        h8env, tmp_path, monkeypatch):
    import main
    reg = h8env.add_registration('analysis-real')
    sent = []
    monkeypatch.setattr(main.manager, 'send_message', AsyncMock(
        side_effect=lambda uid, msg: sent.append(msg.model_dump())))
    monkeypatch.setattr(main, 'get_log_analyzer', lambda: Mock(
        analyze_log=Mock(side_effect=RuntimeError('secret-token private@x.invalid'))))
    monkeypatch.setattr(main, 'get_ai_analyzer', lambda: Mock())
    monkeypatch.setattr(main, 'get_email_service', lambda: Mock())
    with patch.object(main.logger, 'error') as log_error:
        outcome = await main.analyze_error(reg.user_id, _actionable_entry(reg.user_id))
    assert outcome == {'status': 'failed', 'retryable': True,
                       'reason': 'analysis_error'}
    assert sent and sent[-1]['type'] == 'analysis_failed'
    assert sent[-1]['payload'] == {'error': 'Analysis failed'}
    assert not any('secret-token' in str(call) or 'private@x.invalid' in str(call)
                   for call in log_error.call_args_list)

    # Failure notification exceptions still return the documented failure dict.
    monkeypatch.setattr(main.manager, 'send_message', AsyncMock(
        side_effect=RuntimeError(f'{SECRET_SESSION_TOKEN} private@x.invalid')))
    with patch.object(main.logger, 'warning') as log_warning:
        notified = await main.analyze_error(
            reg.user_id, _actionable_entry(reg.user_id))
    assert notified == {'status': 'failed', 'retryable': True,
                        'reason': 'analysis_error'}
    assert not any(SECRET_SESSION_TOKEN in str(call) or 'private@x.invalid' in str(call)
                   for call in log_warning.call_args_list)

    # Non-repo source skips with error_ignored without AI or email side effects.
    sent.clear()
    monkeypatch.setattr(main.manager, 'send_message', AsyncMock(
        side_effect=lambda uid, msg: sent.append(msg.model_dump())))
    main.user_repos[reg.user_id] = RepositoryInfo(
        user_id=reg.user_id, repo_url=reg.repo_url, local_path=str(tmp_path))
    detected = DetectedError(error_type='ValueError', message='m',
                             source_file='missing.py', line_number=1,
                             severity=ErrorSeverity.MEDIUM)
    monkeypatch.setattr(main, 'get_log_analyzer', lambda: Mock(
        analyze_log=Mock(return_value=detected)))
    ai = Mock()
    ai.analyze_error = AsyncMock()
    monkeypatch.setattr(main, 'get_ai_analyzer', lambda: ai)
    outcome = await main.analyze_error(reg.user_id, _actionable_entry(reg.user_id))
    assert outcome == {'status': 'skipped', 'reason': 'non_repo_source'}
    assert sent and sent[-1]['type'] == 'error_ignored'
    assert sent[-1]['payload']['reason'] == 'non_repo_source'
    assert sent[-1]['payload']['source_file'] == 'unknown'
    assert sent[-1]['payload']['message'] == (
        'Error source is outside tracked repository; analysis skipped.')
    ai.analyze_error.assert_not_awaited()


# ---------------------------------------------------------------------------
# Generic executor/defer/cancel/result contracts


@pytest.mark.asyncio
async def test_executor_deferred_timeout_and_defer_failures(h8env, monkeypatch):
    import main
    monkeypatch.setattr(main, 'JOB_DEFER_TIMEOUT_SECONDS', 10.0)
    monkeypatch.setattr(main, 'JOB_RETRY_DELAYS', (0.0, 0.0, 0.0))
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_RETRY_DELAYS', (0.0, 0.0, 0.0))
    clock = [1000.0]
    monkeypatch.setattr(main, 'time', SimpleNamespace(time=lambda: clock[0]))
    h8env.store._now = lambda: clock[0]
    reg = h8env.add_registration('defer')

    async def enqueue_pull(owner):
        return h8env.store.enqueue_claimed(
            main.CHECKOUT_PULL_JOB_KIND,
            _payload_for(h8env, main.CHECKOUT_PULL_JOB_KIND, reg,
                         {'reason': 'periodic'}),
            scope_key=reg.user_id, owner=owner, lease_seconds=120)

    # First deferral consumes no attempt and stays pending without result.
    job = await enqueue_pull('d0')
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'deferred'}
    row = h8env.store.get(job.job_id)
    assert row.status == 'pending' and row.attempts == 0
    assert row.last_error == '' and row.result == {}

    # Defer returning False means ownership was lost.
    job = await enqueue_pull('d1')
    monkeypatch.setattr(h8env.store, 'defer', lambda *a, **k: False)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'lease_lost'}

    # Defer raising leaves ownership/lease untouched and returns deferred.
    job2 = await enqueue_pull('d2')
    monkeypatch.setattr(h8env.store, 'defer',
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError('busy')))
    assert await main._execute_claimed_job(job2, mode='recovery') == {
        'status': 'deferred'}
    assert h8env.store.get(job2.job_id).status == 'running'

    # Restore real defer and advance past timeout -> retryable failure that
    # eventually terminal-fails with static deferral timeout.
    monkeypatch.setattr(h8env.store, 'defer', JobStore.defer.__get__(h8env.store))
    clock[0] = 1000.0
    job3 = await enqueue_pull('d3')
    clock[0] = 1011.0
    for expected_status, expected_error in (
            ('pending', 'Job deferral timeout'),
            ('pending', 'Job deferral timeout'),
            ('failed', 'Job deferral timeout')):
        outcome = await main._execute_claimed_job(job3, mode='recovery')
        assert outcome == {'status': 'failed'}
        row = h8env.store.get(job3.job_id)
        assert row.status == expected_status
        assert row.last_error == expected_error
        if expected_status == 'pending':
            clock[0] += 1.0
            job3 = h8env.store.claim_job(
                job3.job_id, f'd3-next-{clock[0]}', 120)
            assert job3 is not None


@pytest.mark.asyncio
async def test_executor_nonpublication_cancel_unknown_kind_and_bad_result(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('exec')
    log = _actionable_entry(reg.user_id)

    # Handler-internal cancellation records non-retryable Job cancelled.
    async def cancel_self(*args, **kwargs):
        asyncio.current_task().cancel()
        await asyncio.sleep(0)

    monkeypatch.setattr(main, '_execute_analysis_payload', cancel_self)
    job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg,
                     {'log_entry': log.model_dump(mode='json')}),
        scope_key=reg.user_id, owner='c1', lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'cancelled'}
    row = h8env.store.get(job.job_id)
    assert row.status == 'failed' and row.last_error == 'Job cancelled'
    assert row.attempts == 1

    # Unknown kind direct executor failure.
    unknown = h8env.store.enqueue_claimed(
        'unknown_kind', {'user_id': reg.user_id}, scope_key=reg.user_id,
        owner='u1', lease_seconds=120)
    assert await main._execute_claimed_job(unknown, mode='recovery') == {
        'status': 'failed'}
    assert h8env.store.get(unknown.job_id).last_error == 'Unsupported job kind'

    # Invalid result (non-dict / missing status) fails non-retryably.
    job2 = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg,
                     {'log_entry': log.model_dump(mode='json')}),
        scope_key=reg.user_id, owner='b1', lease_seconds=120)
    monkeypatch.setattr(main, '_execute_nonpublication_payload',
                        AsyncMock(return_value=None))
    assert await main._execute_claimed_job(job2, mode='recovery') == {
        'status': 'failed'}
    assert h8env.store.get(job2.job_id).last_error == 'Invalid job result'

    job3 = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg,
                     {'log_entry': log.model_dump(mode='json')}),
        scope_key=reg.user_id, owner='b2', lease_seconds=120)
    monkeypatch.setattr(main, '_execute_nonpublication_payload',
                        AsyncMock(return_value={'status': 'weird'}))
    assert await main._execute_claimed_job(job3, mode='recovery') == {
        'status': 'failed'}
    assert h8env.store.get(job3.job_id).last_error == 'Invalid job result'

    # A returned failed status is terminal with static 'Job failed'.
    job4 = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg,
                     {'log_entry': log.model_dump(mode='json')}),
        scope_key=reg.user_id, owner='b3', lease_seconds=120)
    monkeypatch.setattr(main, '_execute_nonpublication_payload',
                        AsyncMock(return_value={'status': 'failed',
                                                'reason': 'x'}))
    outcome = await main._execute_claimed_job(job4, mode='recovery')
    assert outcome == {'status': 'failed', 'reason': 'x'}
    row4 = h8env.store.get(job4.job_id)
    assert row4.status == 'failed' and row4.last_error == 'Job failed'
    assert row4.result == {'status': 'failed', 'reason': 'x'}


# ---------------------------------------------------------------------------
# Branch/PR review handlers, routes, and identity checkpoints


@pytest.mark.asyncio
async def test_review_branch_api_runs_durable_job_and_resumes_existing_report(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('branch-api')
    diff = {'author': 'dev', 'files': [{'filename': 'processor.py'}]}
    h8env.github.get_branch_diff = AsyncMock(return_value=diff)
    review = _review_result(PRInfo(
        pr_id='branch-feature', pr_number=0, title='Branch Review: feature',
        description='', source_branch='feature', target_branch='main',
        author='dev', repo_url=reg.repo_url), score=91.0)
    review_changes = AsyncMock(return_value=review)
    monkeypatch.setattr(main, '_review_changes', review_changes)
    broadcast = AsyncMock()
    monkeypatch.setattr(main.manager, 'broadcast_dashboard', broadcast)

    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        response = await http.post(
            f'/api/v1/review/{reg.user_id}/branch',
            json={'branch': 'feature', 'base_branch': 'main'})
    assert response.status_code == 200
    assert response.json()['status'] == 'queued'
    jobs = h8env.store.list_jobs(kind=main.REVIEW_BRANCH_JOB_KIND)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.status == 'succeeded'
    assert job.payload['registration_target'] == main._job_registration_target(reg)
    assert job.subject_id == hashlib.sha256(b'feature').hexdigest()[:16]
    assert job.idempotency_key is None
    result = job.result
    assert result['status'] == 'completed' and result['score'] == 91.0
    report = main.get_report_store().get(result['report_id'])
    assert report is not None
    assert report.user_id == reg.user_id and report.report_type == 'review'
    assert report.error_type == 'Branch Review: feature'
    assert report.source_file == 'test/repo'
    broadcast.assert_awaited()
    event = broadcast.await_args.args[0]
    assert event['type'] == 'review_complete'
    assert event['report_id'] == result['report_id']

    # A retry with an existing deterministic report row resumes without
    # repeating diff/AI/notification work or creating another report.
    h8env.github.get_branch_diff.reset_mock()
    review_changes.reset_mock()
    broadcast.reset_mock()
    notify = AsyncMock()
    monkeypatch.setattr(main, '_notify_review', notify)
    resumed = await main._execute_review_branch_payload(
        job, context=main._JobContext(job, h8env.store))
    assert resumed == {'status': 'completed', 'report_id': result['report_id'],
                       'resumed': True}
    h8env.github.get_branch_diff.assert_not_awaited()
    review_changes.assert_not_awaited()
    notify.assert_not_awaited()
    broadcast.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_branch_skips_missing_diff_token_none_and_identity_checks(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('branch-skips')
    payload = _payload_for(h8env, main.REVIEW_BRANCH_JOB_KIND, reg,
                           {'branch': 'feature', 'base_branch': 'main'})

    h8env.github.get_branch_diff = AsyncMock(return_value=None)
    job = h8env.store.enqueue_claimed(
        main.REVIEW_BRANCH_JOB_KIND, payload, scope_key=reg.user_id,
        owner='br1', lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'skipped', 'reason': 'no_diff'}
    assert h8env.store.get(job.job_id).status == 'succeeded'

    no_token = h8env.add_registration('branch-no-token', access_token='',
                                      repo_token='')
    job2 = h8env.store.enqueue_claimed(
        main.REVIEW_BRANCH_JOB_KIND,
        _payload_for(h8env, main.REVIEW_BRANCH_JOB_KIND, no_token,
                     {'branch': 'feature', 'base_branch': 'main'}),
        scope_key=no_token.user_id, owner='br2', lease_seconds=120)
    assert await main._execute_claimed_job(job2, mode='recovery') == {
        'status': 'failed'}
    row2 = h8env.store.get(job2.job_id)
    assert row2.status == 'failed' and row2.last_error == 'No GitHub token available'

    h8env.github.get_branch_diff = AsyncMock(
        return_value={'author': 'dev', 'files': []})
    monkeypatch.setattr(main, '_review_changes', AsyncMock(return_value=None))
    job3 = h8env.store.enqueue_claimed(
        main.REVIEW_BRANCH_JOB_KIND, payload, scope_key=reg.user_id,
        owner='br3', lease_seconds=120)
    assert await main._execute_claimed_job(job3, mode='recovery') == {
        'status': 'skipped', 'reason': 'review_unavailable'}

    # Same-target replacement before an attempt is eligible, and a metadata
    # update's latest token is used.
    reg_rot = h8env.add_registration(
        'branch-rotated', access_token='', repo_token='old-token')
    old_target = main._job_registration_target(reg_rot)
    payload_rot = _payload_for(h8env, main.REVIEW_BRANCH_JOB_KIND, reg_rot,
                               {'branch': 'feature', 'base_branch': 'main'})
    rotated = UserRegistration(**dict(
        reg_rot.model_dump(), repo_token='new-token', access_token='new-token'))
    main.user_registrations[reg_rot.user_id] = rotated
    assert main._job_registration_target(rotated) == old_target
    h8env.github.get_branch_diff = AsyncMock(
        return_value={'author': 'dev', 'files': []})
    monkeypatch.setattr(main, '_review_changes', AsyncMock(
        side_effect=lambda registration, diff, pr_info, *a: _review_result(pr_info)))
    job4 = h8env.store.enqueue_claimed(
        main.REVIEW_BRANCH_JOB_KIND, payload_rot, scope_key=reg_rot.user_id,
        owner='br4', lease_seconds=120)
    assert (await main._execute_claimed_job(job4, mode='recovery'))[
        'status'] == 'completed'
    assert h8env.github.get_branch_diff.await_args.args[4] == 'new-token'


@pytest.mark.asyncio
async def test_review_identity_replacement_during_work_skips_side_effects(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('branch-replace')
    target = main._job_registration_target(reg)
    payload = _payload_for(h8env, main.REVIEW_BRANCH_JOB_KIND, reg,
                           {'branch': 'feature', 'base_branch': 'main'})
    replacement = UserRegistration(**reg.model_dump())

    async def replace_during_diff(*args):
        main.user_registrations[reg.user_id] = replacement
        return {'author': 'dev', 'files': []}

    review_changes = AsyncMock()
    monkeypatch.setattr(main, '_review_changes', review_changes)
    h8env.github.get_branch_diff = AsyncMock(side_effect=replace_during_diff)
    job = h8env.store.enqueue_claimed(
        main.REVIEW_BRANCH_JOB_KIND, payload, scope_key=reg.user_id,
        owner='rep1', lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'skipped', 'reason': 'registration_replaced'}
    review_changes.assert_not_awaited()
    assert main.get_report_store().get(main._job_report_id(job)) is None
    assert main._job_registration_target(replacement) == target


@pytest.mark.asyncio
async def test_review_pr_handler_comment_failure_saves_report_and_true_skips(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('pr-handler')
    pr = PRInfo(pr_id='p7', pr_number=7, title='Fix it', description='Body',
                source_branch='feature', target_branch='main',
                author='dev', repo_url=reg.repo_url)
    payload = _payload_for(h8env, main.REVIEW_PR_JOB_KIND, reg,
                           {'pr': pr.model_dump(mode='json')})
    h8env.github.get_pr_diff = AsyncMock(return_value={'files': []})
    h8env.github.post_pr_comment = AsyncMock(
        side_effect=RuntimeError('comment secret'))
    monkeypatch.setattr(main, '_review_changes', AsyncMock(
        side_effect=lambda registration, diff, pr_info, *a: _review_result(pr_info)))
    job = h8env.store.enqueue_claimed(
        main.REVIEW_PR_JOB_KIND, payload, scope_key=reg.user_id,
        owner='pr1', lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'completed', 'report_id': main._job_report_id(job)}
    assert h8env.store.get(job.job_id).status == 'succeeded'
    report = main.get_report_store().get(main._job_report_id(job))
    assert report is not None and report.error_type == 'PR Review: #7'
    assert report.report_type == 'review' and report.user_id == reg.user_id
    marker = main._review_comment_marker('pr', '7')
    assert h8env.github.post_pr_comment.await_args.kwargs['dedupe_marker'] == marker

    # _review_changes returning None is skipped without dereferencing.
    other = h8env.add_registration('pr-none')
    payload2 = _payload_for(h8env, main.REVIEW_PR_JOB_KIND, other,
                            {'pr': pr.model_dump(mode='json')})
    monkeypatch.setattr(main, '_review_changes', AsyncMock(return_value=None))
    job2 = h8env.store.enqueue_claimed(
        main.REVIEW_PR_JOB_KIND, payload2, scope_key=other.user_id,
        owner='pr2', lease_seconds=120)
    assert await main._execute_claimed_job(job2, mode='recovery') == {
        'status': 'skipped', 'reason': 'review_unavailable'}

    # Replacement while fetching diff skips comments/save.
    reg3 = h8env.add_registration('pr-replace')
    payload3 = _payload_for(h8env, main.REVIEW_PR_JOB_KIND, reg3,
                            {'pr': pr.model_dump(mode='json')})
    replacement = UserRegistration(**reg3.model_dump())

    async def replace_diff(*args, **kwargs):
        main.user_registrations[reg3.user_id] = replacement
        return {'files': []}

    h8env.github.get_pr_diff = AsyncMock(side_effect=replace_diff)
    h8env.github.post_pr_comment = AsyncMock()
    job3 = h8env.store.enqueue_claimed(
        main.REVIEW_PR_JOB_KIND, payload3, scope_key=reg3.user_id,
        owner='pr3', lease_seconds=120)
    assert await main._execute_claimed_job(job3, mode='recovery') == {
        'status': 'skipped', 'reason': 'registration_replaced'}
    h8env.github.post_pr_comment.assert_not_awaited()
    assert main.get_report_store().get(main._job_report_id(job3)) is None


@pytest.mark.asyncio
async def test_pull_request_route_and_branch_error_contracts(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('pr-route')
    pr = PRInfo(pr_id='p9', pr_number=9, title='Route PR', description='',
                source_branch='feature', target_branch='main',
                author='dev', repo_url=reg.repo_url)
    h8env.github.get_pr_diff = AsyncMock(return_value={'files': []})
    h8env.github.post_pr_comment = AsyncMock(return_value={'ok': True, 'url': ''})
    monkeypatch.setattr(main, '_review_changes', AsyncMock(
        side_effect=lambda registration, diff, pr_info, *a: _review_result(pr_info)))
    send_message = AsyncMock()
    monkeypatch.setattr(main.manager, 'send_message', send_message)
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        response = await http.post(
            f'/api/v1/review/{reg.user_id}/pr',
            json=pr.model_dump(mode='json'))
    assert response.status_code == 200
    assert response.json()['status'] == 'queued'
    jobs = h8env.store.list_jobs(kind=main.REVIEW_PR_JOB_KIND)
    assert len(jobs) == 1 and jobs[0].status == 'succeeded'
    assert jobs[0].idempotency_key is None
    assert jobs[0].subject_id == '9'
    send_message.assert_awaited()
    ws_message = send_message.await_args.args[1].model_dump()
    assert ws_message['type'] == 'review_complete'
    assert ws_message['payload']['report_id'] == jobs[0].result['report_id']

    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        bad = await http.post(
            f'/api/v1/review/{reg.user_id}/branch',
            json={'branch': 'x' * 256, 'base_branch': 'main'})
    assert bad.status_code == 400 and bad.json()['detail'] == 'Invalid job payload'
    for bad_number in (True, '9'):
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url='http://testserver') as http:
            bad = await http.post(
                f'/api/v1/review/{reg.user_id}/pr',
                json=dict(pr.model_dump(mode='json'), pr_number=bad_number))
        assert bad.status_code == 400
        assert bad.json()['detail'] == 'Invalid job payload'
    assert len(h8env.store.list_jobs(kind=main.REVIEW_PR_JOB_KIND)) == 1

    monkeypatch.setattr(h8env.store, 'enqueue_claimed',
                        Mock(side_effect=RuntimeError('store down')))
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        branch = await http.post(
            f'/api/v1/review/{reg.user_id}/branch',
            json={'branch': 'feature', 'base_branch': 'main'})
        pr_resp = await http.post(
            f'/api/v1/review/{reg.user_id}/pr',
            json=pr.model_dump(mode='json'))
    assert branch.status_code == 503 and branch.json()['detail'] == 'Job queue unavailable'
    assert pr_resp.status_code == 503 and pr_resp.json()['detail'] == 'Job queue unavailable'


# ---------------------------------------------------------------------------
# Webhook triggers, commit/PR reviews and idempotency


def _push_payload(reg, commit_sha='abcdef0123456789', message='Commit message',
                  before=None, author=None, **extra):
    latest = {'id': commit_sha, 'message': message}
    if before is not None:
        latest['before'] = before
    if author is not None:
        latest['author'] = author
    payload = {
        'repository': {'html_url': reg.repo_url, 'full_name': 'example/repo'},
        'ref': 'refs/heads/main',
        'commits': [latest],
    }
    if before is not None:
        payload['before'] = before
    payload.update(extra)
    return payload


def _pr_webhook_payload(reg, *, number=11, title='PR title', body='PR body',
                        head_sha='headsha1234'):
    return {
        'action': 'opened',
        'repository': {'html_url': reg.repo_url, 'full_name': 'example/repo'},
        'pull_request': {
            'id': 99,
            'number': number,
            'title': title,
            'body': body,
            'head': {'ref': 'feature', 'sha': head_sha},
            'base': {'ref': 'main'},
            'user': {'login': 'dev'},
        },
    }


@pytest.mark.asyncio
async def test_push_webhook_review_idempotent_and_truncates_message(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('push-hook')
    commit_sha = 'abcdef0123456789' * 2
    h8env.github.get_commit_diff = AsyncMock(return_value={'files': []})
    h8env.github.post_commit_comment = AsyncMock(
        return_value={'ok': True, 'url': 'https://github.com/comment'})
    review_changes = AsyncMock(
        side_effect=lambda registration, diff, pr_info, *a: _review_result(pr_info))
    monkeypatch.setattr(main, '_review_changes', review_changes)
    broadcast = AsyncMock()
    monkeypatch.setattr(main.manager, 'broadcast_dashboard', broadcast)
    payload = _push_payload(reg, commit_sha=commit_sha)

    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        response = await http.post(
            '/api/v1/webhook/github', json=payload,
            headers={'X-GitHub-Event': 'push'})
        duplicate = await http.post(
            '/api/v1/webhook/github', json=payload,
            headers={'X-GitHub-Event': 'push'})
    assert response.status_code == 200
    assert response.json() == {
        'status': 'received', 'event': 'push', 'commits': 1,
        'matched_user': reg.user_id}
    assert duplicate.status_code == 200
    jobs = h8env.store.list_jobs(kind=main.REVIEW_COMMIT_JOB_KIND)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.status == 'succeeded'
    target = main._job_registration_target(reg)
    expected_key = (
        f'review_commit:{reg.user_id}:{target}:'
        + hashlib.sha256(commit_sha.encode()).hexdigest())
    assert job.idempotency_key == expected_key
    assert commit_sha not in job.idempotency_key
    assert job.subject_id == hashlib.sha256(commit_sha.encode()).hexdigest()[:16]
    assert job.payload['before_sha'] == ''
    assert job.payload['author'] == ''
    assert h8env.github.get_commit_diff.await_count == 1
    assert review_changes.await_count == 1
    result = job.result
    assert result['status'] == 'completed'
    report = main.get_report_store().get(result['report_id'])
    assert report is not None and report.report_type == 'review'
    assert report.error_type == 'Code Review: Commit message'
    assert report.source_file == reg.repo_url
    broadcast.assert_awaited()
    assert broadcast.await_args.args[0]['type'] == 'review_complete'
    assert broadcast.await_args.args[0]['report_id'] == result['report_id']

    # Overlong commit messages truncate before enqueue.
    payload['commits'][0] = {
        'id': 'f' * 40, 'message': 'M' * 12000,
        'author': {'name': 'A' * 3000},
    }
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        response = await http.post(
            '/api/v1/webhook/github', json=payload,
            headers={'X-GitHub-Event': 'push'})
    assert response.status_code == 200
    jobs = h8env.store.list_jobs(kind=main.REVIEW_COMMIT_JOB_KIND)
    assert len(jobs) == 2
    truncated = next(j for j in jobs if j.payload['commit_sha'] == 'f' * 40)
    assert len(truncated.payload['commit_message']) == 10000
    assert len(truncated.payload['author']) == 2048

    # Non-string optional before/author normalize to empty defaults.
    defaults_payload = _push_payload(
        reg, commit_sha='e' * 40, before=123, author={'name': 123})
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        response = await http.post(
            '/api/v1/webhook/github', json=defaults_payload,
            headers={'X-GitHub-Event': 'push'})
    assert response.status_code == 200
    jobs = h8env.store.list_jobs(kind=main.REVIEW_COMMIT_JOB_KIND)
    assert len(jobs) == 3
    defaulted = next(j for j in jobs if j.payload['commit_sha'] == 'e' * 40)
    assert defaulted.payload['before_sha'] == ''
    assert defaulted.payload['author'] == ''


@pytest.mark.asyncio
async def test_push_webhook_malformed_200_and_store_failure_503(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('push-bad')
    h8env.github.get_commit_diff = AsyncMock(return_value={'files': []})
    monkeypatch.setattr(main, '_review_changes', AsyncMock())
    reg_long = h8env.add_registration(
        'push-long-url', repo_url='https://github.com/' + 'r' * 2100)
    malformed_cases = [
        _push_payload(reg, commit_sha='i' * 129),
        _push_payload(reg, commit_sha=''),
        _push_payload(reg, message=None),
        dict(_push_payload(reg), ref=''),
        dict(_push_payload(reg), ref='refs/heads/' + 'r' * 2050),
        _push_payload(reg_long, commit_sha='j' * 40),
        dict(_push_payload(reg), commits=['not-a-dict']),
    ]
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        for payload in malformed_cases:
            response = await http.post(
                '/api/v1/webhook/github', json=payload,
                headers={'X-GitHub-Event': 'push'})
            assert response.status_code == 200
            body = response.json()
            assert body['status'] == 'received'
            assert body['event'] == 'push'
            assert body['commits'] == 1
            assert body['matched_user'] in (reg.user_id, reg_long.user_id)
    assert h8env.store.list_jobs(kind=main.REVIEW_COMMIT_JOB_KIND) == []

    good = _push_payload(reg)
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        with patch.object(h8env.store, 'enqueue_claimed',
                          side_effect=RuntimeError('store down')):
            response = await http.post(
                '/api/v1/webhook/github', json=good,
                headers={'X-GitHub-Event': 'push'})
    assert response.status_code == 503
    assert response.json()['detail'] == 'Job queue unavailable'
    assert h8env.store.list_jobs(kind=main.REVIEW_COMMIT_JOB_KIND) == []


@pytest.mark.asyncio
async def test_pr_webhook_truncates_strings_idempotency_and_oversize_no_job(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('pr-hook')
    pr_payload = _pr_webhook_payload(
        reg, number=11, title='T' * 700, body='D' * 12000,
        head_sha='head-sha-11')
    h8env.github.get_pr_diff = AsyncMock(return_value={'files': []})
    h8env.github.post_pr_comment = AsyncMock(return_value={'ok': True, 'url': ''})
    review_changes = AsyncMock(
        side_effect=lambda registration, diff, pr_info, *a: _review_result(pr_info))
    monkeypatch.setattr(main, '_review_changes', review_changes)

    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        first = await http.post(
            '/api/v1/webhook/github', json=pr_payload,
            headers={'X-GitHub-Event': 'pull_request'})
        dup = await http.post(
            '/api/v1/webhook/github', json=pr_payload,
            headers={'X-GitHub-Event': 'pull_request'})
    assert first.status_code == 200 and first.json() == {'status': 'received'}
    assert dup.status_code == 200
    jobs = h8env.store.list_jobs(kind=main.REVIEW_PR_JOB_KIND)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.status == 'succeeded'
    assert len(job.payload['pr']['title']) == 500
    assert len(job.payload['pr']['description']) == 10000
    target = main._job_registration_target(reg)
    expected_key = (
        f'review_pr:{reg.user_id}:{target}:11:'
        + hashlib.sha256(b'head-sha-11').hexdigest())
    assert job.idempotency_key == expected_key
    assert 'head-sha-11' not in job.idempotency_key
    assert h8env.github.get_pr_diff.await_count == 1
    assert review_changes.await_count == 1
    assert job.result['status'] == 'completed'
    report = main.get_report_store().get(job.result['report_id'])
    assert report is not None and report.error_type == 'PR Review: #11'

    # Non-truncatable oversize pr_number/bool/string return 200 and no job.
    oversize = _pr_webhook_payload(reg, number=2**63, head_sha='other-sha')
    bad_bool = _pr_webhook_payload(reg, number=True, head_sha='bool-sha')
    bad_string = _pr_webhook_payload(reg, number='9', head_sha='str-sha')
    malformed = {'pull_request': 'bad', 'action': 'opened',
                 'repository': {'html_url': reg.repo_url}}
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        for payload in (oversize, bad_bool, bad_string, malformed):
            response = await http.post(
                '/api/v1/webhook/github', json=payload,
                headers={'X-GitHub-Event': 'pull_request'})
            assert response.status_code == 200
            assert response.json() == {'status': 'received'}
    assert len(h8env.store.list_jobs(kind=main.REVIEW_PR_JOB_KIND)) == 1

    # Store failure is a retryable webhook 503.
    valid = _pr_webhook_payload(reg, number=12, head_sha='head-sha-12')
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        with patch.object(h8env.store, 'enqueue_claimed',
                          side_effect=RuntimeError('store down')):
            response = await http.post(
                '/api/v1/webhook/github', json=valid,
                headers={'X-GitHub-Event': 'pull_request'})
    assert response.status_code == 503
    assert response.json()['detail'] == 'Job queue unavailable'


# ---------------------------------------------------------------------------
# Checkout attach/pull jobs and routes


@pytest.mark.asyncio
async def test_checkout_attach_handler_broadcasts_only_attached(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('attach-direct')
    info = RepositoryInfo(user_id=reg.user_id, repo_url=reg.repo_url,
                          local_path='C:/attach', current_branch='main')
    h8env.github.prepare_checkout = AsyncMock(return_value=info)
    broadcast = AsyncMock()
    monkeypatch.setattr(main.manager, 'broadcast_dashboard', broadcast)
    payload = _payload_for(h8env, main.CHECKOUT_ATTACH_JOB_KIND, reg,
                           {'reason': 'register', 'broadcast': True})

    main.user_repos[reg.user_id] = info
    job_existing = h8env.store.enqueue_claimed(
        main.CHECKOUT_ATTACH_JOB_KIND, payload, scope_key=reg.user_id,
        owner='ca1', lease_seconds=120)
    assert await main._execute_claimed_job(job_existing, mode='recovery') == {
        'status': 'completed', 'outcome': 'existing'}
    broadcast.assert_not_awaited()

    main.user_repos.pop(reg.user_id, None)
    job_attached = h8env.store.enqueue_claimed(
        main.CHECKOUT_ATTACH_JOB_KIND, payload, scope_key=reg.user_id,
        owner='ca2', lease_seconds=120)
    assert await main._execute_claimed_job(job_attached, mode='recovery') == {
        'status': 'completed', 'outcome': 'attached'}
    broadcast.assert_awaited_once()
    event = broadcast.await_args.args[0]
    assert event['type'] == 'connection'
    assert event['message'] == f'Repository cloned for {reg.user_id}'


@pytest.mark.asyncio
async def test_register_route_durable_clone_unique_keys_and_enqueue_failure(
        h8env, monkeypatch):
    import main
    uid = 'route-clone'
    h8env.uids.append(uid)
    body = {
        'user_id': uid,
        'repo_url': 'https://github.com/example/repo',
        'base_branch': 'main',
        'repo_token': SECRET_REG_TOKEN,
        'email': SECRET_EMAIL,
        'created_at': '2026-01-02T10:00:00+00:00',
    }
    info = RepositoryInfo(user_id=uid, repo_url=body['repo_url'],
                          local_path='C:/route-clone', current_branch='main')
    h8env.github.prepare_checkout = AsyncMock(return_value=info)
    broadcast = AsyncMock()
    monkeypatch.setattr(main.manager, 'broadcast_dashboard', broadcast)
    token_store = main.get_token_store()
    try:
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url='http://testserver') as http:
            first = await http.post('/api/v1/register', json=body)
        assert first.status_code == 200 and first.json()['status'] == 'success'
        assert main.user_repos.get(uid) is info
        jobs = h8env.store.list_jobs(kind=main.CHECKOUT_ATTACH_JOB_KIND)
        assert len(jobs) == 1 and jobs[0].status == 'succeeded'
        first_job = jobs[0]
        assert first_job.result == {'status': 'completed', 'outcome': 'attached'}
        assert first_job.payload['reason'] == 'register'
        assert first_job.payload['broadcast'] is True
        assert first_job.idempotency_key.startswith(
            f'checkout_attach:{uid}:{first_job.payload["registration_target"]}:')
        broadcast.assert_awaited()

        # Same-target delete/re-register gets a fresh request key and job.
        token_store.delete_registration(uid)
        main.user_registrations.pop(uid, None)
        main.user_repos.pop(uid, None)
        main._registration_owners.pop(uid, None)
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url='http://testserver') as http:
            second = await http.post('/api/v1/register', json=body)
        assert second.status_code == 200
        jobs = h8env.store.list_jobs(kind=main.CHECKOUT_ATTACH_JOB_KIND)
        assert len(jobs) == 2
        assert len({j.idempotency_key for j in jobs}) == 2

        # Enqueue failure after persistence returns 503 but keeps registration.
        fail_uid = 'route-clone-fail'
        h8env.uids.append(fail_uid)
        fail_body = dict(body, user_id=fail_uid,
                         created_at='2026-01-03T10:00:00+00:00')
        with patch.object(h8env.store, 'enqueue_claimed',
                          side_effect=RuntimeError('queue down')):
            async with AsyncClient(transport=ASGITransport(app=main.app),
                                   base_url='http://testserver') as http:
                failed = await http.post('/api/v1/register', json=fail_body)
        assert failed.status_code == 503
        assert failed.json()['detail'] == 'Clone job queue unavailable'
        assert fail_uid in main.user_registrations
        assert token_store.get_registration(fail_uid) is not None
        assert all(j.scope_key != fail_uid
                   for j in h8env.store.list_jobs(kind=main.CHECKOUT_ATTACH_JOB_KIND))
    finally:
        token_store.delete_registration(uid)
        token_store.delete_registration('route-clone-fail')


@pytest.mark.asyncio
async def test_checkout_pull_handler_outcomes_and_cache_invalidation(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('pull-handler')
    info = RepositoryInfo(user_id=reg.user_id, repo_url=reg.repo_url,
                          local_path='C:/pull', current_branch='main',
                          latest_commit='abc123')
    main.user_repos[reg.user_id] = info
    payload = _payload_for(h8env, main.CHECKOUT_PULL_JOB_KIND, reg,
                           {'reason': 'sync'})
    delete_cached = AsyncMock()
    monkeypatch.setattr(cache_module, 'delete_cached', delete_cached)
    h8env.github.pull_repository = AsyncMock(return_value=True)

    job = h8env.store.enqueue_claimed(
        main.CHECKOUT_PULL_JOB_KIND, payload, scope_key=reg.user_id,
        owner='pu1', lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'completed', 'pull': 'pulled'}
    delete_cached.assert_awaited_once_with('ast:repo:pull-handler:abc123')

    # Pull returning false is a completed skip with no retry.
    delete_cached.reset_mock()
    h8env.github.pull_repository = AsyncMock(return_value=False)
    job2 = h8env.store.enqueue_claimed(
        main.CHECKOUT_PULL_JOB_KIND, payload, scope_key=reg.user_id,
        owner='pu2', lease_seconds=120)
    assert await main._execute_claimed_job(job2, mode='recovery') == {
        'status': 'skipped', 'reason': 'pull_not_applied'}
    assert h8env.store.get(job2.job_id).status == 'succeeded'
    delete_cached.assert_not_awaited()

    # Missing mapping: sync skips not_attached.
    main.user_repos.pop(reg.user_id, None)
    job3 = h8env.store.enqueue_claimed(
        main.CHECKOUT_PULL_JOB_KIND, payload, scope_key=reg.user_id,
        owner='pu3', lease_seconds=120)
    assert await main._execute_claimed_job(job3, mode='recovery') == {
        'status': 'skipped', 'reason': 'not_attached'}

    # Replacement during pull skips with same-target reason and no cache work.
    main.user_repos[reg.user_id] = info
    replacement = UserRegistration(**dict(reg.model_dump(), repo_token='rotated'))
    async def replace_during_pull(*args, **kwargs):
        main.user_registrations[reg.user_id] = replacement
        return True

    delete_cached.reset_mock()
    h8env.github.pull_repository = AsyncMock(side_effect=replace_during_pull)
    job4 = h8env.store.enqueue_claimed(
        main.CHECKOUT_PULL_JOB_KIND, payload, scope_key=reg.user_id,
        owner='pu4', lease_seconds=120)
    assert await main._execute_claimed_job(job4, mode='recovery') == {
        'status': 'skipped', 'reason': 'registration_replaced'}
    delete_cached.assert_not_awaited()

    # Mapping replaced during pull skips without cache invalidation.
    main.user_repos[reg.user_id] = info
    replacement_info = RepositoryInfo(
        user_id=reg.user_id, repo_url=reg.repo_url,
        local_path='C:/pull-new', current_branch='main',
        latest_commit='newhead')

    async def replace_mapping_during_pull(*args, **kwargs):
        main.user_repos[reg.user_id] = replacement_info
        return True

    delete_cached.reset_mock()
    h8env.github.pull_repository = AsyncMock(
        side_effect=replace_mapping_during_pull)
    job4b = h8env.store.enqueue_claimed(
        main.CHECKOUT_PULL_JOB_KIND, payload, scope_key=reg.user_id,
        owner='pu4b', lease_seconds=120)
    assert await main._execute_claimed_job(job4b, mode='recovery') == {
        'status': 'skipped', 'reason': 'pull_not_applied'}
    delete_cached.assert_not_awaited()

    # Changed target/deletion during pull is registration_changed.
    reg2 = h8env.add_registration('pull-changed')
    info2 = RepositoryInfo(user_id=reg2.user_id, repo_url=reg2.repo_url,
                           local_path='C:/pull2', current_branch='main',
                           latest_commit='def456')
    main.user_repos[reg2.user_id] = info2
    payload2 = _payload_for(h8env, main.CHECKOUT_PULL_JOB_KIND, reg2,
                            {'reason': 'sync'})
    changed = UserRegistration(**dict(reg2.model_dump(),
                                      repo_url='https://github.com/example/other'))
    async def change_during_pull(*args, **kwargs):
        main.user_registrations[reg2.user_id] = changed
        return True
    h8env.github.pull_repository = AsyncMock(side_effect=change_during_pull)
    job5 = h8env.store.enqueue_claimed(
        main.CHECKOUT_PULL_JOB_KIND, payload2, scope_key=reg2.user_id,
        owner='pu5', lease_seconds=120)
    assert await main._execute_claimed_job(job5, mode='recovery') == {
        'status': 'skipped', 'reason': 'registration_changed'}

    # Deleted registration during pull also skips registration_changed.
    reg3 = h8env.add_registration('pull-deleted')
    info3 = RepositoryInfo(user_id=reg3.user_id, repo_url=reg3.repo_url,
                           local_path='C:/pull3', current_branch='main',
                           latest_commit='del123')
    main.user_repos[reg3.user_id] = info3
    payload3 = _payload_for(h8env, main.CHECKOUT_PULL_JOB_KIND, reg3,
                            {'reason': 'sync'})

    async def delete_during_pull(*args, **kwargs):
        main.user_registrations.pop(reg3.user_id, None)
        return True

    h8env.github.pull_repository = AsyncMock(side_effect=delete_during_pull)
    job6 = h8env.store.enqueue_claimed(
        main.CHECKOUT_PULL_JOB_KIND, payload3, scope_key=reg3.user_id,
        owner='pu6', lease_seconds=120)
    assert await main._execute_claimed_job(job6, mode='recovery') == {
        'status': 'skipped', 'reason': 'registration_changed'}


@pytest.mark.asyncio
async def test_manual_sync_routes_cleanup_and_store_failure(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('manual-sync')
    info = RepositoryInfo(user_id=reg.user_id, repo_url=reg.repo_url,
                          local_path='C:/manual', current_branch='main',
                          latest_commit='deadbeef')
    main.user_repos[reg.user_id] = info
    h8env.github.pull_repository = AsyncMock(return_value=True)
    delete_cached = AsyncMock()
    monkeypatch.setattr(cache_module, 'delete_cached', delete_cached)
    main._checkout_attach_failures[reg.user_id] = {
        'registration': reg, 'attempts': 1, 'next_at': 0.0}
    main._checkout_attach_requests[reg.user_id] = reg
    running = asyncio.create_task(asyncio.sleep(30))
    main._checkout_attachment_tasks[reg.user_id] = running
    try:
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url='http://testserver') as http:
            response = await http.post(f'/api/v1/repo/{reg.user_id}/sync')
        assert response.status_code == 200 and response.json()['status'] == 'queued'
        assert reg.user_id not in main._checkout_attach_failures
        assert reg.user_id not in main._checkout_attach_requests
        assert main._checkout_attachment_tasks[reg.user_id] is running
        assert not running.done()
        jobs = h8env.store.list_jobs(kind=main.CHECKOUT_PULL_JOB_KIND)
        assert len(jobs) == 1 and jobs[0].status == 'succeeded'
        assert jobs[0].payload['reason'] == 'sync'
        assert jobs[0].idempotency_key is None
        assert jobs[0].result == {'status': 'completed', 'pull': 'pulled'}
        delete_cached.assert_awaited_once_with('ast:repo:manual-sync:deadbeef')

        # Enqueue store failure is 503 with cleanup already applied and no job.
        reg2 = h8env.add_registration('manual-sync-fail')
        info2 = RepositoryInfo(user_id=reg2.user_id, repo_url=reg2.repo_url,
                               local_path='C:/manual2', current_branch='main')
        main.user_repos[reg2.user_id] = info2
        main._checkout_attach_failures[reg2.user_id] = {
            'registration': reg2, 'attempts': 1, 'next_at': 0.0}
        main._checkout_attach_requests[reg2.user_id] = reg2
        with patch.object(h8env.store, 'enqueue_claimed',
                          side_effect=RuntimeError('queue down')):
            async with AsyncClient(transport=ASGITransport(app=main.app),
                                   base_url='http://testserver') as http:
                failed = await http.post(f'/api/v1/repo/{reg2.user_id}/sync')
        assert failed.status_code == 503
        assert failed.json()['detail'] == 'Job queue unavailable'
        assert reg2.user_id not in main._checkout_attach_failures
        assert reg2.user_id not in main._checkout_attach_requests
        assert h8env.store.list_jobs(kind=main.CHECKOUT_PULL_JOB_KIND) == jobs
    finally:
        if not running.done():
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
        main._checkout_attachment_tasks.pop(reg.user_id, None)


@pytest.mark.asyncio
async def test_manual_sync_without_checkout_enqueues_unique_attach(h8env):
    import main
    reg = h8env.add_registration('manual-attach')
    info = RepositoryInfo(user_id=reg.user_id, repo_url=reg.repo_url,
                          local_path='C:/manual-attach', current_branch='main')
    h8env.github.prepare_checkout = AsyncMock(return_value=info)
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        response = await http.post(f'/api/v1/repo/{reg.user_id}/sync')
    assert response.status_code == 200
    jobs = h8env.store.list_jobs(kind=main.CHECKOUT_ATTACH_JOB_KIND)
    assert len(jobs) == 1 and jobs[0].status == 'succeeded'
    job = jobs[0]
    assert job.payload['reason'] == 'sync'
    assert job.payload['broadcast'] is False
    assert job.idempotency_key.startswith(
        f'checkout_attach:{reg.user_id}:{job.payload["registration_target"]}:')
    assert job.result == {'status': 'completed', 'outcome': 'attached'}


# ---------------------------------------------------------------------------
# Manual analysis, WS failure, commit edge cases, and privacy


@pytest.mark.asyncio
async def test_manual_analysis_route_persists_jobs_and_cancels_on_errors(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('manual-analysis')
    main.manager.log_buffers[reg.user_id] = [
        _actionable_entry(reg.user_id, 'first error'),
        _actionable_entry(reg.user_id, 'second error'),
    ]
    analyze = AsyncMock(return_value={'status': 'completed', 'report_id': 'rid'})
    monkeypatch.setattr(main, 'analyze_error', analyze)
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        response = await http.post(f'/api/v1/analyze/{reg.user_id}')
    assert response.status_code == 200
    body = response.json()
    assert body['status'] == 'queued' and body['error_count'] == 2
    assert len(body['job_ids']) == 2
    jobs = h8env.store.list_jobs(kind=main.ANALYSIS_JOB_KIND)
    assert len(jobs) == 2
    assert all(j.status == 'succeeded' for j in jobs)
    assert all(j.payload['user_id'] == reg.user_id for j in jobs)
    assert analyze.await_count == 2

    # Validation failure on the second job cancels the first claimed job.
    reg2 = h8env.add_registration('manual-analysis-bad')
    main.manager.log_buffers[reg2.user_id] = [
        _actionable_entry(reg2.user_id, 'one'),
        _actionable_entry(reg2.user_id, 'two'),
    ]
    orig_normalize = main._normalize_job_payload
    calls = {'n': 0}

    def fail_second(kind, payload, *, truncate):
        calls['n'] += 1
        if calls['n'] == 2:
            raise ValueError('Invalid job payload')
        return orig_normalize(kind, payload, truncate=truncate)

    monkeypatch.setattr(main, '_normalize_job_payload', fail_second)
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        bad = await http.post(f'/api/v1/analyze/{reg2.user_id}')
    assert bad.status_code == 400 and bad.json()['detail'] == 'Invalid job payload'
    bad_jobs = [j for j in h8env.store.list_jobs(kind=main.ANALYSIS_JOB_KIND)
                if j.payload.get('user_id') == reg2.user_id]
    assert len(bad_jobs) == 1 and bad_jobs[0].status == 'cancelled'
    monkeypatch.setattr(main, '_normalize_job_payload', orig_normalize)

    # Store failure on the second enqueue cancels the first and returns 503.
    reg3 = h8env.add_registration('manual-analysis-store-fail')
    main.manager.log_buffers[reg3.user_id] = [
        _actionable_entry(reg3.user_id, 'one'),
        _actionable_entry(reg3.user_id, 'two'),
    ]
    orig_enqueue = h8env.store.enqueue_claimed
    calls = {'n': 0}

    def enqueue_second_fails(*args, **kwargs):
        calls['n'] += 1
        if calls['n'] == 2:
            raise RuntimeError('queue down')
        return orig_enqueue(*args, **kwargs)

    monkeypatch.setattr(h8env.store, 'enqueue_claimed', enqueue_second_fails)
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        unavailable = await http.post(f'/api/v1/analyze/{reg3.user_id}')
    assert unavailable.status_code == 503
    assert unavailable.json()['detail'] == 'Job queue unavailable'
    store_jobs = [j for j in h8env.store.list_jobs(kind=main.ANALYSIS_JOB_KIND)
                  if j.payload.get('user_id') == reg3.user_id]
    assert len(store_jobs) == 1 and store_jobs[0].status == 'cancelled'


def test_ws_analysis_enqueue_failure_sends_static_failure(h8env, monkeypatch):
    import main
    uid = 'ws-failure'
    h8env.uids.append(uid)
    body = {
        'user_id': uid,
        'repo_url': 'https://github.com/example/repo',
        'base_branch': 'main',
        'repo_token': SECRET_REG_TOKEN,
        'email': SECRET_EMAIL,
    }
    token_store = main.get_token_store()
    try:
        with TestClient(main.app) as http:
            assert http.post('/api/v1/register', json=body).status_code == 200
            with patch.object(h8env.store, 'enqueue_claimed',
                              side_effect=RuntimeError('tok_secret private@example.invalid')):
                with http.websocket_connect(f'/ws/logs/{uid}') as ws:
                    ws.send_json({
                        'level': 'ERROR',
                        'message': 'tok_secret private@example.invalid',
                        'source_file': 'processor.py',
                        'line_number': 4,
                    })
                    message = ws.receive_json()
                    assert message['type'] == 'analysis_failed'
                    assert message['payload'] == {'error': 'Analysis failed'}
    finally:
        token_store.delete_registration(uid)


@pytest.mark.asyncio
async def test_commit_review_comment_failure_none_and_token_failure(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('commit-edge')
    payload = _payload_for(h8env, main.REVIEW_COMMIT_JOB_KIND, reg, {
        'repo_url': reg.repo_url, 'ref': 'refs/heads/main',
        'before_sha': '', 'commit_sha': 'c' * 40,
        'commit_message': 'fix bug', 'author': 'dev'})
    h8env.github.default_token = ''
    h8env.github.get_commit_diff = AsyncMock(return_value={'files': []})
    h8env.github.post_commit_comment = AsyncMock(
        side_effect=RuntimeError('comment secret-token'))
    monkeypatch.setattr(main, '_review_changes', AsyncMock(
        side_effect=lambda registration, diff, pr_info, *a: _review_result(pr_info)))
    job = h8env.store.enqueue_claimed(
        main.REVIEW_COMMIT_JOB_KIND, payload, scope_key=reg.user_id,
        owner='cmt1', lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'completed', 'report_id': main._job_report_id(job)}
    report = main.get_report_store().get(main._job_report_id(job))
    assert report is not None and report.report_type == 'review'
    assert report.error_type == 'Code Review: fix bug'
    assert report.source_file == reg.repo_url

    # _review_changes None -> skipped review_unavailable.
    job2 = h8env.store.enqueue_claimed(
        main.REVIEW_COMMIT_JOB_KIND, payload, scope_key=reg.user_id,
        owner='cmt2', lease_seconds=120)
    monkeypatch.setattr(main, '_review_changes', AsyncMock(return_value=None))
    assert await main._execute_claimed_job(job2, mode='recovery') == {
        'status': 'skipped', 'reason': 'review_unavailable'}

    # No valid token (including placeholder default) is a terminal failure.
    reg_no_token = h8env.add_registration(
        'commit-no-token', access_token='', repo_token='')
    payload_no_token = _payload_for(h8env, main.REVIEW_COMMIT_JOB_KIND,
                                    reg_no_token, {
        'repo_url': reg_no_token.repo_url, 'ref': 'refs/heads/main',
        'before_sha': '', 'commit_sha': 'd' * 40,
        'commit_message': 'msg', 'author': ''})
    h8env.github.default_token = 'changeme'
    job3 = h8env.store.enqueue_claimed(
        main.REVIEW_COMMIT_JOB_KIND, payload_no_token,
        scope_key=reg_no_token.user_id, owner='cmt3', lease_seconds=120)
    assert await main._execute_claimed_job(job3, mode='recovery') == {
        'status': 'failed'}
    row3 = h8env.store.get(job3.job_id)
    assert row3.status == 'failed' and row3.last_error == 'No GitHub token available'


@pytest.mark.asyncio
async def test_h8_trigger_handler_logs_and_stored_fields_are_private(
        h8env, monkeypatch, caplog):
    import logging
    import main
    caplog.set_level(logging.INFO)
    reg = h8env.add_registration('privacy')
    input_markers = [
        'tok_WS_LEAK', 'tok_BRANCH_LEAK', 'tok_PR_LEAK',
        'tok_COMMIT_LEAK', 'tok_REF_LEAK',
        'author-input@example.invalid', 'input-pr@example.invalid',
        'private@example.invalid',
    ]
    registration_markers = [
        SECRET_REG_TOKEN, SECRET_ACCESS_TOKEN, SECRET_EMAIL, SECRET_NOTIFY,
    ]
    session_markers = [SECRET_SESSION_TOKEN]
    all_markers = input_markers + registration_markers + session_markers

    # Manual analysis job with input text in the declared log_entry field.
    main.manager.log_buffers[reg.user_id] = [LogEntry.model_validate({
        'level': 'ERROR', 'user_id': reg.user_id,
        'message': 'tok_WS_LEAK private@example.invalid',
        'source_file': 'processor.py'})]
    monkeypatch.setattr(main, 'analyze_error', AsyncMock(
        return_value={'status': 'completed', 'report_id': 'rid'}))
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        assert (await http.post(f'/api/v1/analyze/{reg.user_id}')).status_code == 200

    # Branch review with input text in declared branch fields.
    h8env.github.get_branch_diff = AsyncMock(
        return_value={'author': 'author-input@example.invalid', 'files': []})
    monkeypatch.setattr(main, '_review_changes', AsyncMock(
        side_effect=lambda registration, diff, pr_info, *a: _review_result(pr_info)))
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        assert (await http.post(
            f'/api/v1/review/{reg.user_id}/branch',
            json={'branch': 'feature/tok_BRANCH_LEAK', 'base_branch': 'main'}
        )).status_code == 200

    # PR webhook with input text in title/description/author and comment failure.
    h8env.github.get_pr_diff = AsyncMock(return_value={'files': []})
    h8env.github.post_pr_comment = AsyncMock(
        side_effect=RuntimeError('tok_PR_LEAK private@example.invalid'))
    pr_payload = _pr_webhook_payload(
        reg, number=21, title='tok_PR_LEAK private@example.invalid',
        body='tok_PR_LEAK', head_sha='head-21')
    pr_payload['pull_request']['user']['login'] = 'input-pr@example.invalid'
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        assert (await http.post(
            '/api/v1/webhook/github', json=pr_payload,
            headers={'X-GitHub-Event': 'pull_request'})).status_code == 200

    # PR API trigger with input text and session token headers/cookies.
    pr_model = PRInfo(
        pr_id='privacy-pr', pr_number=23, title='tok_PR_LEAK private@example.invalid',
        description='input-pr@example.invalid', source_branch='feature',
        target_branch='main', author='tok_PR_LEAK', repo_url=reg.repo_url)
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        assert (await http.post(
            f'/api/v1/review/{reg.user_id}/pr',
            json=pr_model.model_dump(mode='json'),
            headers={'Cookie': f'session_token={SECRET_SESSION_TOKEN}',
                     'Authorization': f'Bearer {SECRET_SESSION_TOKEN}'})).status_code == 200

    # Commit webhook with input text in message/author/ref and comment failure.
    h8env.github.get_commit_diff = AsyncMock(return_value={'files': []})
    h8env.github.post_commit_comment = AsyncMock(
        side_effect=RuntimeError('tok_COMMIT_LEAK private@example.invalid'))
    push_payload = _push_payload(reg, commit_sha='e' * 40,
                                 message='tok_COMMIT_LEAK',
                                 author={'name': 'author-input@example.invalid'})
    push_payload['ref'] = 'refs/heads/tok_REF_LEAK'
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        assert (await http.post(
            '/api/v1/webhook/github', json=push_payload,
            headers={'X-GitHub-Event': 'push'})).status_code == 200

    # Register clone trigger with registration secrets and session cookie.
    clone_uid = 'privacy-clone'
    h8env.uids.append(clone_uid)
    token_store = main.get_token_store()
    clone_info = RepositoryInfo(
        user_id=clone_uid, repo_url=reg.repo_url,
        local_path='C:/privacy-clone', current_branch='main')
    h8env.github.prepare_checkout = AsyncMock(return_value=clone_info)
    clone_body = {
        'user_id': clone_uid, 'repo_url': reg.repo_url,
        'base_branch': 'main', 'repo_token': SECRET_REG_TOKEN,
        'email': SECRET_EMAIL, 'notification_email': SECRET_NOTIFY,
        'created_at': '2026-01-03T10:00:00+00:00',
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url='http://testserver') as http:
            clone_resp = await http.post(
                '/api/v1/register', json=clone_body,
                headers={'Cookie': f'session_token={SECRET_SESSION_TOKEN}'})
        assert clone_resp.status_code == 200
    finally:
        token_store.delete_registration(clone_uid)

    # Failure path with exception text containing secrets.
    reg_fail = h8env.add_registration('privacy-fail')
    fail_job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg_fail, {
            'log_entry': _actionable_entry(
                reg_fail.user_id,
                'tok_WS_LEAK private@example.invalid').model_dump(mode='json')}),
        scope_key=reg_fail.user_id, owner='privacy-fail', lease_seconds=120)
    monkeypatch.setattr(main, 'analyze_error', AsyncMock(
        side_effect=RuntimeError(
            f'{SECRET_SESSION_TOKEN} tok_WS_LEAK private@example.invalid')))
    assert await main._execute_claimed_job(fail_job, mode='recovery') == {
        'status': 'failed'}

    # Cross-type report conflict path also stores only static failure text.
    reg_conflict = h8env.add_registration('privacy-conflict')
    conflict_job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg_conflict, {
            'log_entry': _actionable_entry(
                reg_conflict.user_id,
                'tok_WS_LEAK private@example.invalid').model_dump(mode='json')}),
        scope_key=reg_conflict.user_id, owner='privacy-conflict',
        lease_seconds=120)
    main.get_report_store().insert(
        'privacy-conflict', 'privacy-conflict.html',
        report_type='review', user_id=reg_conflict.user_id,
        report_id=main._job_report_id(conflict_job))
    assert await main._execute_claimed_job(conflict_job, mode='recovery') == {
        'status': 'failed'}
    assert h8env.store.get(conflict_job.job_id).last_error == 'Report ID conflict'

    # Checkout pull/attach jobs carry no registration metadata.
    info = RepositoryInfo(user_id=reg.user_id, repo_url=reg.repo_url,
                          local_path='C:/privacy', current_branch='main',
                          latest_commit='head')
    main.user_repos[reg.user_id] = info
    h8env.github.pull_repository = AsyncMock(return_value=True)
    monkeypatch.setattr(cache_module, 'delete_cached', AsyncMock())
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        assert (await http.post(f'/api/v1/repo/{reg.user_id}/sync')).status_code == 200

    jobs = h8env.store.list_jobs(limit=100)
    assert len(jobs) >= 5
    for job in jobs:
        payload_json = job.payload_json
        for marker in registration_markers + session_markers:
            for value in (job.subject_id, job.idempotency_key or '',
                          payload_json, job.progress_json, job.result_json,
                          job.last_error):
                assert marker not in value
        for marker in input_markers:
            for value in (job.subject_id, job.idempotency_key or '',
                          job.progress_json, job.result_json, job.last_error):
                assert marker not in value
    private_logs = []
    for record in caplog.records:
        if record.name in ('server', 'email_service'):
            private_logs.append(record.getMessage())
    joined = '\n'.join(private_logs)
    for marker in all_markers:
        assert marker not in joined


@pytest.mark.asyncio
async def test_periodic_pull_loop_enqueues_without_direct_pull(
        h8env, monkeypatch, caplog):
    import logging
    import main
    caplog.set_level(logging.WARNING, logger='server')
    reg = h8env.add_registration('periodic')
    info = RepositoryInfo(user_id=reg.user_id, repo_url=reg.repo_url,
                          local_path='C:/periodic', current_branch='main',
                          latest_commit='entry')
    main.user_repos[reg.user_id] = info
    monkeypatch.setattr(main.config.github, 'pull_interval_minutes', 0.02)
    monkeypatch.setattr(main, '_load_registrations', lambda: None)
    monkeypatch.setattr(main, '_initial_checkout_attach',
                        AsyncMock(return_value=None))

    async def hold_worker():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise

    monkeypatch.setattr(main, '_job_worker_loop', hold_worker)
    h8env.github.pull_repository = AsyncMock(return_value=True)
    delete_cached = AsyncMock()
    monkeypatch.setattr(cache_module, 'delete_cached', delete_cached)
    original_enqueue = h8env.store.enqueue
    failing = {'flag': True}

    def flaky_enqueue(*args, **kwargs):
        if failing['flag']:
            raise RuntimeError('secret-token private@example.invalid')
        return original_enqueue(*args, **kwargs)

    monkeypatch.setattr(h8env.store, 'enqueue', flaky_enqueue)
    async with main.app.router.lifespan_context(main.app):
        await _wait_until(
            lambda: any('Periodic pull enqueue failed' in r.getMessage()
                        for r in caplog.records), timeout=3.0)
        failing['flag'] = False
        await _wait_until(
            lambda: len(h8env.store.list_jobs(kind=main.CHECKOUT_PULL_JOB_KIND)) >= 1,
            timeout=3.0)
        jobs = h8env.store.list_jobs(kind=main.CHECKOUT_PULL_JOB_KIND)
        assert jobs
        job = jobs[0]
        assert job.status == 'pending'
        assert job.scope_key == reg.user_id and job.subject_id == ''
        assert job.payload['reason'] == 'periodic'
        assert job.idempotency_key.startswith(
            f'periodic_pull:{reg.user_id}:'
            f'{main._job_registration_target(reg)}:1:')
        assert h8env.github.pull_repository.await_count == 0
        delete_cached.assert_not_awaited()
        warning_text = '\n'.join(
            r.getMessage() for r in caplog.records
            if r.name in ('server', 'email_service'))
        for marker in (SECRET_REG_TOKEN, SECRET_ACCESS_TOKEN,
                       SECRET_EMAIL, SECRET_NOTIFY, SECRET_SESSION_TOKEN):
            assert marker not in warning_text
            for scheduled_job in jobs:
                for value in (
                        scheduled_job.subject_id,
                        scheduled_job.idempotency_key or '',
                        scheduled_job.payload_json,
                        scheduled_job.progress_json,
                        scheduled_job.result_json,
                        scheduled_job.last_error):
                    assert marker not in value
        duplicate = original_enqueue(
            job.kind, job.payload, subject_id='', scope_key=reg.user_id,
            idempotency_key=job.idempotency_key,
            max_attempts=main.CHECKOUT_ATTACH_MAX_ATTEMPTS)
        assert duplicate.job_id == job.job_id
        assert len(h8env.store.list_jobs(
            kind=main.CHECKOUT_PULL_JOB_KIND)) == 1


@pytest.mark.asyncio
async def test_analysis_failed_outcome_resumes_late_report_and_retries_errors(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('analysis-late')
    log = _actionable_entry(reg.user_id)
    payload = _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg, {
        'log_entry': log.model_dump(mode='json')})
    job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND, payload, scope_key=reg.user_id,
        owner='late1', lease_seconds=120)
    report_id = main._job_report_id(job)

    async def fail_after_persisting(user_id, entry, *, report_id=None):
        assert report_id == main._job_report_id(job)
        main.get_report_store().insert(
            'late', 'late.html', report_type='analysis', user_id=reg.user_id,
            report_id=report_id)
        return {'status': 'failed', 'retryable': True, 'report_id': 'other'}

    monkeypatch.setattr(main, 'analyze_error', fail_after_persisting)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'completed', 'report_id': report_id, 'resumed': True}
    row = h8env.store.get(job.job_id)
    assert row.status == 'succeeded' and row.last_error == ''

    # Unexpected exceptions retry with static class-only last_error and delay.
    reg2 = h8env.add_registration('analysis-unexpected')
    job2 = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg2,
                     {'log_entry': _actionable_entry(reg2.user_id).model_dump(mode='json')}),
        scope_key=reg2.user_id, owner='late2', lease_seconds=120)
    async def boom(*args, **kwargs):
        raise RuntimeError('secret-token private@example.invalid')
    monkeypatch.setattr(main, '_execute_analysis_payload', boom)
    started = time.time()
    assert await main._execute_claimed_job(job2, mode='recovery') == {
        'status': 'failed'}
    row2 = h8env.store.get(job2.job_id)
    assert row2.status == 'pending' and row2.last_error == 'RuntimeError'
    assert 'secret-token' not in row2.last_error
    assert row2.attempts == 1
    delay = main.JOB_RETRY_DELAYS[0]
    assert row2.available_at >= started + delay - 1.0


def test_save_report_existing_conflict_and_concurrent_path(h8env, tmp_path,
                                                          monkeypatch):
    import main
    import services.email_service as email_module
    service = main.get_email_service()
    store = main.get_report_store()
    rid = 'abcdef123456'
    existing_path = tmp_path / 'existing.html'
    existing_path.write_text('existing', encoding='utf-8')
    store.insert(str(existing_path), existing_path.name, report_type='analysis',
                 user_id='u1', report_id=rid)
    path, got = service._save_report(
        '<p>x</p>', 'E', user_id='u1', report_id=rid)
    assert path == str(existing_path) and got == rid
    with pytest.raises(ValueError, match='Report ID conflict'):
        service._save_report('<p>x</p>', 'E', user_id='u2', report_id=rid)
    with pytest.raises(ValueError, match='Invalid report ID'):
        service._save_report('<p>x</p>', 'E', user_id='u1', report_id='bad')

    rid2 = 'bbbbccccc111'
    concurrent_path = tmp_path / 'concurrent.html'
    concurrent_path.write_text('concurrent', encoding='utf-8')

    def simulate_concurrent_insert(path_arg, html_arg, **metadata):
        store.insert(str(concurrent_path), concurrent_path.name,
                     report_type='analysis', user_id='u1',
                     report_id=metadata['report_id'])
        return metadata['report_id']

    monkeypatch.setattr(email_module, 'save_html_report', simulate_concurrent_insert)
    path2, got2 = service._save_report(
        '<p>y</p>', 'E', user_id='u1', report_id=rid2)
    assert path2 == str(concurrent_path) and got2 == rid2

    rid3 = 'ccccddddeeee'
    removed_path = tmp_path / 'removed.html'

    def simulate_lost_record(path_arg, html_arg, **metadata):
        saved = store.insert(str(removed_path), removed_path.name,
                             report_type='analysis', user_id='u1',
                             report_id=metadata['report_id'])
        store.delete(saved)
        return saved

    monkeypatch.setattr(email_module, 'save_html_report', simulate_lost_record)
    with pytest.raises(RuntimeError, match='Saved report record missing'):
        service._save_report('<p>z</p>', 'E', user_id='u1', report_id=rid3)


@pytest.mark.asyncio
async def test_executor_nonpublication_task_cancellation_defers(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('np-cancel')
    job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg,
                     {'log_entry': _actionable_entry(reg.user_id).model_dump(mode='json')}),
        scope_key=reg.user_id, owner='np-cancel-owner', lease_seconds=120)
    entered = asyncio.Event()

    async def slow_payload(job_arg, *, context):
        entered.set()
        await asyncio.sleep(60)
        return {'status': 'completed'}

    monkeypatch.setattr(main, '_execute_nonpublication_payload', slow_payload)
    task = asyncio.create_task(main._execute_claimed_job(job, mode='live'))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = h8env.store.get(job.job_id)
    assert row.status == 'pending' and row.attempts == 0
    assert row.lease_owner == '' and row.lease_expires_at is None
    assert row.last_error == '' and row.result == {}


@pytest.mark.asyncio
async def test_live_wrapper_marks_attempted_after_lease_verification(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('live-attempt')
    job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg,
                     {'log_entry': _actionable_entry(reg.user_id).model_dump(mode='json')}),
        scope_key=reg.user_id, owner='live-owner', lease_seconds=120)
    attempted = [False]
    await main._run_claimed_job(job.job_id, 'other-owner', attempted)
    assert attempted == [False]
    executed = AsyncMock(return_value={'status': 'completed'})
    monkeypatch.setattr(main, '_execute_claimed_job', executed)
    await main._run_claimed_job(job.job_id, 'live-owner', attempted)
    assert attempted == [True]
    executed.assert_awaited_once()


@pytest.mark.asyncio
async def test_executor_rejects_malformed_and_oversize_stored_payloads(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('bad-stored')
    target = main._job_registration_target(reg)
    malformed = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND,
        {'user_id': reg.user_id, 'registration_target': target,
         'log_entry': 'secret-payload-marker'},
        scope_key=reg.user_id, owner='bad-stored-1', lease_seconds=120)
    assert await main._execute_claimed_job(malformed, mode='recovery') == {
        'status': 'failed'}
    row = h8env.store.get(malformed.job_id)
    assert row.status == 'failed' and row.last_error == 'Invalid job payload'
    assert 'secret-payload-marker' not in row.last_error

    good = _payload_for(h8env, main.REVIEW_BRANCH_JOB_KIND, reg, {
        'branch': 'feature/oversize', 'base_branch': 'main'})
    oversize = h8env.store.enqueue_claimed(
        main.REVIEW_BRANCH_JOB_KIND, good, scope_key=reg.user_id,
        owner='bad-stored-2', lease_seconds=120)
    monkeypatch.setattr(main.config, 'max_request_bytes', 32)
    assert await main._execute_claimed_job(oversize, mode='recovery') == {
        'status': 'failed'}
    row2 = h8env.store.get(oversize.job_id)
    assert row2.status == 'failed'
    assert row2.last_error == 'Job payload exceeds limits'
    assert 'secret-payload-marker' not in row2.last_error


@pytest.mark.asyncio
async def test_checkout_attach_durable_retry_accounting_and_manual_sync_reset(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('attach-retry')
    clock = [1000.0]
    h8env.store._now = lambda: clock[0]
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_RETRY_DELAYS', (5.0, 30.0, 120.0))
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_MAX_ATTEMPTS', 3)
    h8env.github.prepare_checkout = AsyncMock(
        side_effect=RuntimeError('clone failed'))
    payload = _payload_for(h8env, main.CHECKOUT_ATTACH_JOB_KIND, reg, {
        'reason': 'register', 'broadcast': False})
    job = h8env.store.enqueue_claimed(
        main.CHECKOUT_ATTACH_JOB_KIND, payload, scope_key=reg.user_id,
        owner='attach-r1', lease_seconds=120, max_attempts=3)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'failed'}
    row = h8env.store.get(job.job_id)
    assert row.status == 'pending' and row.attempts == 1
    assert row.last_error == 'Checkout attach failed'
    assert row.available_at == pytest.approx(clock[0] + 5.0)
    assert main._checkout_attach_failures[reg.user_id]['attempts'] == 1
    assert h8env.store.claim_next(
        'attach-early', 120, kinds=(main.CHECKOUT_ATTACH_JOB_KIND,),
        scope_keys={reg.user_id}) is None

    clock[0] += 6.0
    job2 = h8env.store.claim_next(
        'attach-r2', 120, kinds=(main.CHECKOUT_ATTACH_JOB_KIND,),
        scope_keys={reg.user_id})
    assert job2 is not None and job2.job_id == job.job_id
    assert await main._execute_claimed_job(job2, mode='recovery') == {
        'status': 'failed'}
    row = h8env.store.get(job.job_id)
    assert row.status == 'pending' and row.attempts == 2
    assert row.available_at == pytest.approx(clock[0] + 30.0)
    assert main._checkout_attach_failures[reg.user_id]['attempts'] == 2

    clock[0] += 31.0
    job3 = h8env.store.claim_next(
        'attach-r3', 120, kinds=(main.CHECKOUT_ATTACH_JOB_KIND,),
        scope_keys={reg.user_id})
    assert job3 is not None and job3.job_id == job.job_id
    assert await main._execute_claimed_job(job3, mode='recovery') == {
        'status': 'failed'}
    row = h8env.store.get(job.job_id)
    assert row.status == 'failed' and row.attempts == 3
    assert row.last_error == 'Checkout attach failed'
    assert main._checkout_attach_failures[reg.user_id]['attempts'] == 3

    info = RepositoryInfo(user_id=reg.user_id, repo_url=reg.repo_url,
                          local_path='C:/attach-after-failure',
                          current_branch='main', latest_commit='abc')
    h8env.github.prepare_checkout = AsyncMock(return_value=info)
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url='http://testserver') as http:
        response = await http.post(f'/api/v1/repo/{reg.user_id}/sync')
    assert response.status_code == 200
    assert response.json()['status'] == 'queued'
    assert reg.user_id not in main._checkout_attach_failures
    assert main.user_repos.get(reg.user_id) is info
    jobs = h8env.store.list_jobs(kind=main.CHECKOUT_ATTACH_JOB_KIND)
    assert len(jobs) == 2
    manual = [j for j in jobs if j.job_id != job.job_id]
    assert len(manual) == 1 and manual[0].status == 'succeeded'
    assert manual[0].payload['reason'] == 'sync'
    assert manual[0].result == {'status': 'completed', 'outcome': 'attached'}


@pytest.mark.asyncio
async def test_worker_claims_all_kinds_and_recovers_pending_and_aborted_jobs(
        h8env, monkeypatch):
    import main
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    monkeypatch.setattr(main, 'JOB_POLL_SECONDS', 0.01)
    monkeypatch.setattr(main, 'JOB_HEARTBEAT_SECONDS', 0.05)
    monkeypatch.setattr(main.config, 'workers', 1)
    reg = h8env.add_registration('worker-kinds')
    uid = reg.user_id
    info = RepositoryInfo(user_id=uid, repo_url=reg.repo_url,
                          local_path='C:/worker-kinds', current_branch='main',
                          latest_commit='abc123')
    main.user_repos[uid] = info
    clock = [1000.0]
    h8env.store._now = lambda: clock[0]

    monkeypatch.setattr(main, 'analyze_error', AsyncMock(
        return_value={'status': 'completed', 'report_id': 'aaaabbbbcccc'}))
    h8env.github.get_branch_diff = AsyncMock(
        return_value={'author': 'dev', 'files': []})
    h8env.github.get_pr_diff = AsyncMock(return_value={'files': []})
    h8env.github.get_commit_diff = AsyncMock(return_value={'files': []})
    h8env.github.post_pr_comment = AsyncMock(return_value={'ok': True, 'url': ''})
    h8env.github.post_commit_comment = AsyncMock(
        return_value={'ok': True, 'url': ''})
    h8env.github.pull_repository = AsyncMock(return_value=True)
    monkeypatch.setattr(main, '_review_changes', AsyncMock(
        side_effect=lambda registration, diff, pr_info, *a: _review_result(pr_info)))
    monkeypatch.setattr(main.manager, 'broadcast_dashboard', AsyncMock())
    monkeypatch.setattr(main.manager, 'send_message', AsyncMock())
    monkeypatch.setattr(cache_module, 'delete_cached', AsyncMock())

    analysis_payload = _payload_for(h8env, main.ANALYSIS_JOB_KIND, reg, {
        'log_entry': _actionable_entry(uid).model_dump(mode='json')})
    # Simulate a response aborting before its background task runs: the job is
    # left running and recovered only after its lease expires.
    aborted = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND, analysis_payload, scope_key=uid,
        owner='aborted-before-background', lease_seconds=10,
        max_attempts=main._job_max_attempts(main.ANALYSIS_JOB_KIND))
    clock[0] = 1011.0

    pr = PRInfo(pr_id='worker-pr', pr_number=21, title='Worker PR',
                description='worker', source_branch='feature',
                target_branch='main', author='dev', repo_url=reg.repo_url)
    pending_specs = [
        (main.REVIEW_BRANCH_JOB_KIND, _payload_for(
            h8env, main.REVIEW_BRANCH_JOB_KIND, reg,
            {'branch': 'feature/worker', 'base_branch': 'main'})),
        (main.REVIEW_PR_JOB_KIND, _payload_for(
            h8env, main.REVIEW_PR_JOB_KIND, reg, {'pr': pr.model_dump(mode='json')})),
        (main.REVIEW_COMMIT_JOB_KIND, _payload_for(
            h8env, main.REVIEW_COMMIT_JOB_KIND, reg, {
                'repo_url': reg.repo_url, 'ref': 'refs/heads/main',
                'before_sha': 'b' * 40, 'commit_sha': 'a' * 40,
                'commit_message': 'worker commit', 'author': 'dev'})),
        (main.CHECKOUT_ATTACH_JOB_KIND, _payload_for(
            h8env, main.CHECKOUT_ATTACH_JOB_KIND, reg,
            {'reason': 'register', 'broadcast': False})),
        (main.CHECKOUT_PULL_JOB_KIND, _payload_for(
            h8env, main.CHECKOUT_PULL_JOB_KIND, reg, {'reason': 'periodic'})),
    ]
    pending_jobs = []
    for kind, payload in pending_specs:
        pending_jobs.append(h8env.store.enqueue(
            kind, payload, subject_id=main._job_subject_id(kind, payload),
            scope_key=uid, max_attempts=main._job_max_attempts(kind)))
    expected_ids = [aborted.job_id] + [job.job_id for job in pending_jobs]

    original_claim = h8env.store.claim_next
    seen_kinds = []

    def claim_spy(*args, **kwargs):
        seen_kinds.append(kwargs.get('kinds'))
        return original_claim(*args, **kwargs)

    monkeypatch.setattr(h8env.store, 'claim_next', claim_spy)
    loop_task = asyncio.create_task(main._job_worker_loop())
    try:
        await _wait_until(
            lambda: all(h8env.store.get(job_id).status in (
                'succeeded', 'failed', 'cancelled') for job_id in expected_ids),
            timeout=15.0)
    finally:
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
    rows = [h8env.store.get(job_id) for job_id in expected_ids]
    assert all(row.status == 'succeeded' for row in rows)
    assert {row.kind for row in rows} == {
        main.ANALYSIS_JOB_KIND, main.REVIEW_BRANCH_JOB_KIND,
        main.REVIEW_PR_JOB_KIND, main.REVIEW_COMMIT_JOB_KIND,
        main.CHECKOUT_ATTACH_JOB_KIND, main.CHECKOUT_PULL_JOB_KIND,
    }
    assert h8env.store.get(aborted.job_id).attempts == 2
    assert seen_kinds
    assert set(seen_kinds[0]) == set(main.DURABLE_JOB_KINDS)
    assert main.PUBLISH_JOB_KIND in main.DURABLE_JOB_KINDS


@pytest.mark.asyncio
async def test_review_pr_and_commit_existing_report_resume_skips_side_effects(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('review-resume')
    uid = reg.user_id
    pr = PRInfo(pr_id='resume-pr', pr_number=31, title='Resume PR',
                description='body', source_branch='feature',
                target_branch='main', author='dev', repo_url=reg.repo_url)
    cases = [
        (main.REVIEW_PR_JOB_KIND, {
            'pr': pr.model_dump(mode='json')}),
        (main.REVIEW_COMMIT_JOB_KIND, {
            'repo_url': reg.repo_url, 'ref': 'refs/heads/main',
            'before_sha': 'b' * 40, 'commit_sha': 'a' * 40,
            'commit_message': 'resume commit', 'author': 'dev'}),
    ]
    for index, (kind, extra) in enumerate(cases):
        payload = _payload_for(h8env, kind, reg, extra)
        job = h8env.store.enqueue_claimed(
            kind, payload, scope_key=uid, owner=f'resume-{index}',
            lease_seconds=120)
        report_id = main._job_report_id(job)
        main.get_report_store().insert(
            f'resume-{index}', f'resume-{index}.html',
            report_type='review', user_id=uid, report_id=report_id)
        h8env.github.get_pr_diff = AsyncMock()
        h8env.github.post_pr_comment = AsyncMock()
        h8env.github.get_commit_diff = AsyncMock()
        h8env.github.post_commit_comment = AsyncMock()
        review_changes = AsyncMock()
        notify = AsyncMock()
        send_message = AsyncMock()
        broadcast = AsyncMock()
        monkeypatch.setattr(main, '_review_changes', review_changes)
        monkeypatch.setattr(main, '_notify_review', notify)
        monkeypatch.setattr(main.manager, 'send_message', send_message)
        monkeypatch.setattr(main.manager, 'broadcast_dashboard', broadcast)
        outcome = await main._execute_claimed_job(job, mode='recovery')
        assert outcome == {'status': 'completed', 'report_id': report_id,
                           'resumed': True}
        h8env.github.get_pr_diff.assert_not_awaited()
        h8env.github.post_pr_comment.assert_not_awaited()
        h8env.github.get_commit_diff.assert_not_awaited()
        h8env.github.post_commit_comment.assert_not_awaited()
        review_changes.assert_not_awaited()
        notify.assert_not_awaited()
        send_message.assert_not_awaited()
        broadcast.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkout_attach_deferred_refunds_attempt(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('attach-deferred')
    payload = _payload_for(h8env, main.CHECKOUT_ATTACH_JOB_KIND, reg, {
        'reason': 'register', 'broadcast': False})
    main._checkout_local_locks[reg.user_id] = {
        'lock': asyncio.Lock(), 'refs': 0, 'poisoned': True}
    try:
        job = h8env.store.enqueue_claimed(
            main.CHECKOUT_ATTACH_JOB_KIND, payload, scope_key=reg.user_id,
            owner='attach-defer', lease_seconds=120)
        assert await main._execute_claimed_job(job, mode='recovery') == {
            'status': 'deferred'}
        row = h8env.store.get(job.job_id)
        assert row.status == 'pending' and row.attempts == 0
        assert row.lease_owner == '' and row.lease_expires_at is None
        assert row.last_error == '' and row.result == {}
        assert reg.user_id not in main._checkout_attach_failures
    finally:
        main._checkout_local_locks.pop(reg.user_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', [
    'analyze_log', 'review_branch', 'review_pr', 'review_commit',
    'checkout_attach', 'checkout_pull',
])
async def test_shutdown_deferral_for_each_nonpublication_kind(
        h8env, monkeypatch, kind):
    import main
    reg = h8env.add_registration(f'cancel-{kind}')
    job = h8env.store.enqueue_claimed(
        kind, _sample_payload(h8env, kind, reg, None),
        scope_key=reg.user_id, owner=f'cancel-owner-{kind}', lease_seconds=120)
    entered = asyncio.Event()

    async def slow_payload(job_arg, *, context):
        entered.set()
        await asyncio.sleep(60)
        return {'status': 'completed'}

    monkeypatch.setattr(main, '_execute_nonpublication_payload', slow_payload)
    task = asyncio.create_task(main._execute_claimed_job(job, mode='live'))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = h8env.store.get(job.job_id)
    assert row.status == 'pending' and row.attempts == 0
    assert row.lease_owner == '' and row.lease_expires_at is None
    assert row.last_error == '' and row.result == {}


@pytest.mark.asyncio
async def test_periodic_pull_missing_mapping_defers_for_multiworker_affinity(
        h8env, monkeypatch):
    import main

    class LockRedis:
        def __init__(self):
            self.locks = {}

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.locks:
                return False
            self.locks[key] = value
            return True

        async def eval(self, script, numkeys, key, owner, *args):
            if self.locks.get(key) != owner:
                return 0
            if 'expire' in script:
                return 1
            if 'del' in script:
                self.locks.pop(key, None)
                return 1
            return 0

    clock = [1000.0]
    h8env.store._now = lambda: clock[0]
    monkeypatch.setattr(main, 'time', SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(main.config, 'workers', 2)
    fake = LockRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    reg = h8env.add_registration('affinity')
    uid = reg.user_id
    payload = _payload_for(h8env, main.CHECKOUT_PULL_JOB_KIND, reg, {
        'reason': 'periodic'})
    job = h8env.store.enqueue_claimed(
        main.CHECKOUT_PULL_JOB_KIND, payload, scope_key=uid,
        owner='affinity-1', lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'deferred'}
    row = h8env.store.get(job.job_id)
    assert row.status == 'pending' and row.attempts == 0
    assert row.lease_owner == '' and row.last_error == ''
    # Another worker with the local mapping can claim after the defer delay.
    info = RepositoryInfo(user_id=uid, repo_url=reg.repo_url,
                          local_path='C:/affinity', current_branch='main',
                          latest_commit='aff1')
    main.user_repos[uid] = info
    h8env.github.pull_repository = AsyncMock(return_value=True)
    delete_cached = AsyncMock()
    monkeypatch.setattr(cache_module, 'delete_cached', delete_cached)
    clock[0] += main.CHECKOUT_ATTACH_DEFER_SECONDS + 1.0
    claimed = h8env.store.claim_next(
        'affinity-2', 120, kinds=(main.CHECKOUT_PULL_JOB_KIND,),
        scope_keys={uid})
    assert claimed is not None and claimed.job_id == job.job_id
    assert await main._execute_claimed_job(claimed, mode='recovery') == {
        'status': 'completed', 'pull': 'pulled'}
    assert h8env.store.get(job.job_id).attempts == 1
    delete_cached.assert_awaited_once_with(f'ast:repo:{uid}:aff1')


@pytest.mark.asyncio
async def test_periodic_pull_poisoned_lock_defers_then_times_out(
        h8env, monkeypatch):
    import main
    clock = [1000.0]
    h8env.store._now = lambda: clock[0]
    monkeypatch.setattr(main, 'time', SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(main, 'JOB_DEFER_TIMEOUT_SECONDS', 10.0)
    monkeypatch.setattr(main, 'JOB_RETRY_DELAYS', (0.0, 0.0, 0.0))
    monkeypatch.setattr(main, 'CHECKOUT_ATTACH_RETRY_DELAYS', (0.0, 0.0, 0.0))
    monkeypatch.setattr(main.config, 'workers', 1)
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    reg = h8env.add_registration('poison-pull')
    uid = reg.user_id
    main.user_repos[uid] = RepositoryInfo(
        user_id=uid, repo_url=reg.repo_url, local_path='C:/poison',
        current_branch='main', latest_commit='poison1')
    main._checkout_local_locks[uid] = {
        'lock': asyncio.Lock(), 'refs': 0, 'poisoned': True}
    try:
        payload = _payload_for(h8env, main.CHECKOUT_PULL_JOB_KIND, reg, {
            'reason': 'periodic'})
        job = h8env.store.enqueue_claimed(
            main.CHECKOUT_PULL_JOB_KIND, payload, scope_key=uid,
            owner='poison-0', lease_seconds=120)
        assert await main._execute_claimed_job(job, mode='recovery') == {
            'status': 'deferred'}
        row = h8env.store.get(job.job_id)
        assert row.status == 'pending' and row.attempts == 0
        assert row.last_error == ''
        clock[0] = 1011.0
        for index in range(3):
            claimed = h8env.store.claim_next(
                f'poison-{index + 1}', 120,
                kinds=(main.CHECKOUT_PULL_JOB_KIND,), scope_keys={uid})
            assert claimed is not None and claimed.job_id == job.job_id
            outcome = await main._execute_claimed_job(claimed, mode='recovery')
            assert outcome == {'status': 'failed'}
            row = h8env.store.get(job.job_id)
            assert row.last_error == 'Job deferral timeout'
            expected = 'failed' if index == 2 else 'pending'
            assert row.status == expected
            if expected == 'pending':
                assert row.attempts == index + 1
    finally:
        main._checkout_local_locks.pop(uid, None)


@pytest.mark.asyncio
async def test_same_target_replacement_before_retry_uses_latest_token(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('rotate-retry')
    uid = reg.user_id
    monkeypatch.setattr(main, 'JOB_RETRY_DELAYS', (0.0, 0.0, 0.0))
    h8env.github.get_branch_diff = AsyncMock(
        side_effect=[RuntimeError('first attempt failed'),
                     {'author': 'dev', 'files': []}])
    monkeypatch.setattr(main, '_review_changes', AsyncMock(
        side_effect=lambda registration, diff, pr_info, *a: _review_result(pr_info)))
    payload = _payload_for(h8env, main.REVIEW_BRANCH_JOB_KIND, reg, {
        'branch': 'feature/retry', 'base_branch': 'main'})
    job = h8env.store.enqueue_claimed(
        main.REVIEW_BRANCH_JOB_KIND, payload, scope_key=uid,
        owner='rotate-1', lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'failed'}
    row = h8env.store.get(job.job_id)
    assert row.status == 'pending' and row.attempts == 1
    assert row.last_error == 'RuntimeError'
    rotated = UserRegistration(**dict(
        reg.model_dump(), repo_token='new-token', access_token='new-token'))
    main.user_registrations[uid] = rotated
    claimed = h8env.store.claim_next(
        'rotate-2', 120, kinds=(main.REVIEW_BRANCH_JOB_KIND,),
        scope_keys={uid})
    assert claimed is not None and claimed.job_id == job.job_id
    assert await main._execute_claimed_job(claimed, mode='recovery') == {
        'status': 'completed', 'report_id': main._job_report_id(job),
        'score': 86.0}
    assert h8env.github.get_branch_diff.await_count == 2
    assert h8env.github.get_branch_diff.await_args_list[1].args[4] == 'new-token'


def test_ws_invalid_log_and_trigger_job_are_private(h8env, monkeypatch, caplog):
    import logging
    import time
    import main
    caplog.set_level(logging.INFO)
    reg = h8env.add_registration('ws-privacy')
    monkeypatch.setattr(main, 'analyze_error', AsyncMock(
        return_value={'status': 'completed', 'report_id': 'aaaabbbbcccc'}))
    invalid_marker = 'tok_INVALID_LOG_SECRET private@example.invalid'
    with TestClient(main.app) as http:
        with http.websocket_connect(
                f'/ws/logs/{reg.user_id}',
                headers={'Cookie': f'session_token={SECRET_SESSION_TOKEN}'}) as ws:
            ws.send_text('{"bad": "tok_INVALID_LOG_SECRET"')
            first = ws.receive_json()
            assert first['type'] == 'error'
            assert first['payload'] == {
                'message': 'Invalid log format', 'details': 'JSONDecodeError'}
            assert 'tok_INVALID_LOG_SECRET' not in json.dumps(first)
            ws.send_json({'level': invalid_marker, 'message': 'line'})
            second = ws.receive_json()
            assert second['type'] == 'error'
            assert second['payload'] == {
                'message': 'Invalid log format', 'details': 'ValidationError'}
            assert 'tok_INVALID_LOG_SECRET' not in json.dumps(second)
            assert 'private@example.invalid' not in json.dumps(second)
            ws.send_json({
                'level': 'ERROR', 'user_id': reg.user_id,
                'message': 'tok_WS_LEAK private@example.invalid',
                'source_file': 'processor.py',
            })
            assert ws.receive_json()['type'] == 'error_received'
            deadline = time.monotonic() + 5.0
            job = None
            while time.monotonic() < deadline:
                rows = h8env.store.list_jobs(kind=main.ANALYSIS_JOB_KIND)
                if rows and rows[0].status == 'succeeded':
                    job = rows[0]
                    break
                time.sleep(0.02)
            assert job is not None and job.status == 'succeeded'

    for marker in (SECRET_REG_TOKEN, SECRET_ACCESS_TOKEN,
                   SECRET_EMAIL, SECRET_NOTIFY, SECRET_SESSION_TOKEN):
        for value in (job.subject_id, job.idempotency_key or '',
                      job.payload_json, job.progress_json,
                      job.result_json, job.last_error):
            assert marker not in value
    for marker in ('tok_INVALID_LOG_SECRET', 'tok_WS_LEAK',
                   'private@example.invalid'):
        for value in (job.subject_id, job.idempotency_key or '',
                      job.progress_json, job.result_json, job.last_error):
            assert marker not in value
    logs = '\n'.join(
        record.getMessage() for record in caplog.records
        if record.name in ('server', 'email_service'))
    for marker in ('tok_INVALID_LOG_SECRET', 'tok_WS_LEAK',
                   'private@example.invalid', SECRET_SESSION_TOKEN):
        assert marker not in logs


def test_ws_error_enqueue_order_and_validation_failure_static(h8env, monkeypatch,
                                                              caplog):
    import logging
    import time
    import main
    caplog.set_level(logging.INFO)
    reg = h8env.add_registration('ws-order')
    order = []
    original_enqueue = h8env.store.enqueue_claimed

    def enqueue_spy(*args, **kwargs):
        order.append('enqueue')
        return original_enqueue(*args, **kwargs)

    monkeypatch.setattr(h8env.store, 'enqueue_claimed', enqueue_spy)
    original_send = main.manager.send_message

    async def send_spy(uid, message):
        order.append(message.type)
        return await original_send(uid, message)

    monkeypatch.setattr(main.manager, 'send_message', send_spy)
    monkeypatch.setattr(main, 'analyze_error', AsyncMock(
        return_value={'status': 'completed', 'report_id': 'aaaabbbbcccc'}))
    with TestClient(main.app) as http:
        with http.websocket_connect(f'/ws/logs/{reg.user_id}') as ws:
            ws.send_json({
                'level': 'ERROR', 'user_id': reg.user_id,
                'message': 'boom', 'source_file': 'processor.py'})
            assert ws.receive_json()['type'] == 'error_received'
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                rows = h8env.store.list_jobs(kind=main.ANALYSIS_JOB_KIND)
                if rows and rows[0].status == 'succeeded':
                    break
                time.sleep(0.02)
            assert h8env.store.list_jobs(kind=main.ANALYSIS_JOB_KIND)
            assert order.index('enqueue') < order.index('error_received')

            # Force trigger payload validation failure: static analysis_failed,
            # no error_received, and no second job.
            original_normalize = main._normalize_job_payload

            def reject_analysis(kind, payload, *, truncate):
                if kind == main.ANALYSIS_JOB_KIND:
                    raise ValueError('tok_VALIDATE_LEAK private@example.invalid')
                return original_normalize(kind, payload, truncate=truncate)

            monkeypatch.setattr(main, '_normalize_job_payload', reject_analysis)
            ws.send_json({
                'level': 'ERROR', 'user_id': reg.user_id,
                'message': 'tok_VALIDATE_LEAK private@example.invalid',
                'source_file': 'processor.py'})
            rejected = ws.receive_json()
            assert rejected['type'] == 'analysis_failed'
            assert rejected['payload'] == {'error': 'Analysis failed'}
            assert 'tok_VALIDATE_LEAK' not in json.dumps(rejected)
            assert len(h8env.store.list_jobs(kind=main.ANALYSIS_JOB_KIND)) == 1
            assert order.count('error_received') == 1
    logs = '\n'.join(
        record.getMessage() for record in caplog.records
        if record.name in ('server', 'email_service'))
    assert 'tok_VALIDATE_LEAK' not in logs
    assert 'private@example.invalid' not in logs


@pytest.mark.asyncio
async def test_real_analyze_error_success_and_email_save_logs_are_private(
        h8env, monkeypatch, caplog):
    import logging
    import main
    caplog.set_level(logging.INFO)
    reg = h8env.add_registration('real-success')
    send = []
    monkeypatch.setattr(main.manager, 'send_message', AsyncMock(
        side_effect=lambda uid, message: send.append(message.model_dump())))
    broadcast = AsyncMock()
    monkeypatch.setattr(main.manager, 'broadcast_dashboard', broadcast)
    report_id = 'a1b2c3d4e5f6'
    outcome = await main.analyze_error(
        reg.user_id,
        _actionable_entry(reg.user_id, 'tok_REAL_LEAK private@example.invalid'),
        report_id=report_id)
    assert outcome['status'] == 'completed'
    assert outcome['report_id'] == report_id
    assert send and send[-1]['type'] == 'analysis_complete'
    await asyncio.sleep(0)
    error_events = [call.args[0] for call in broadcast.await_args_list
                    if call.args and isinstance(call.args[0], dict)
                    and call.args[0].get('type') == 'error']
    assert error_events
    dashboard_error = error_events[0]
    assert dashboard_error['user_id'] == reg.user_id
    assert dashboard_error['message'].startswith(f'[{reg.user_id}] ')
    assert 'tok_REAL_LEAK' in dashboard_error['message']
    record = main.get_report_store().get(report_id)
    assert record is not None and record.user_id == reg.user_id
    logs = [(record.name, record.getMessage()) for record in caplog.records
            if record.name in ('server', 'email_service')]
    joined = '\n'.join(message for _, message in logs)
    for marker in ('tok_REAL_LEAK', 'private@example.invalid',
                   SECRET_REG_TOKEN, SECRET_ACCESS_TOKEN,
                   SECRET_EMAIL, SECRET_NOTIFY, SECRET_SESSION_TOKEN):
        assert marker not in joined
    save_logs = [message for name, message in logs
                 if name == 'email_service' and 'Report saved' in message]
    assert save_logs
    assert all(report_id in message and '.html' not in message
               and 'private@example' not in message for message in save_logs)


@pytest.mark.asyncio
async def test_review_identity_replacement_during_ai_and_after_report_skips_side_effects(
        h8env, monkeypatch):
    import main
    for index, kind in enumerate((
            main.REVIEW_BRANCH_JOB_KIND, main.REVIEW_PR_JOB_KIND,
            main.REVIEW_COMMIT_JOB_KIND)):
        reg = h8env.add_registration(f'review-id-ai-{index}')
        uid = reg.user_id
        h8env.github.get_branch_diff = AsyncMock(return_value={'files': []})
        h8env.github.get_pr_diff = AsyncMock(return_value={'files': []})
        h8env.github.get_commit_diff = AsyncMock(return_value={'files': []})
        h8env.github.post_pr_comment = AsyncMock()
        h8env.github.post_commit_comment = AsyncMock()
        notify = AsyncMock()
        broadcast = AsyncMock()
        send = AsyncMock()
        monkeypatch.setattr(main, '_notify_review', notify)
        monkeypatch.setattr(main.manager, 'broadcast_dashboard', broadcast)
        monkeypatch.setattr(main.manager, 'send_message', send)
        payload = _sample_payload(h8env, kind, reg, None)
        replacement = UserRegistration(**dict(
            reg.model_dump(), repo_token='rotated-id'))

        async def replace_in_ai(registration, diff, pr_info, *a,
                                _uid=uid, _replacement=replacement):
            main.user_registrations[_uid] = _replacement
            return _review_result(pr_info)

        monkeypatch.setattr(main, '_review_changes', replace_in_ai)
        job = h8env.store.enqueue_claimed(
            kind, payload, scope_key=uid, owner=f'id-ai-{index}',
            lease_seconds=120)
        assert await main._execute_claimed_job(job, mode='recovery') == {
            'status': 'skipped', 'reason': 'registration_replaced'}
        h8env.github.post_pr_comment.assert_not_awaited()
        h8env.github.post_commit_comment.assert_not_awaited()
        notify.assert_not_awaited()
        broadcast.assert_not_awaited()
        send.assert_not_awaited()
        assert main.get_report_store().get(main._job_report_id(job)) is None

        reg2 = h8env.add_registration(f'review-id-late-{index}')
        uid2 = reg2.user_id
        payload2 = _sample_payload(h8env, kind, reg2, None)
        replacement2 = UserRegistration(**dict(
            reg2.model_dump(), repo_token='late-rotated'))
        monkeypatch.setattr(main, '_review_changes', AsyncMock(
            side_effect=lambda registration, diff, pr_info, *a:
                _review_result(pr_info)))
        original_save = main._save_review_job_report

        def save_then_replace(*args, _uid=uid2,
                              _replacement=replacement2, **kwargs):
            report_id = original_save(*args, **kwargs)
            main.user_registrations[_uid] = _replacement
            return report_id

        monkeypatch.setattr(main, '_save_review_job_report', save_then_replace)
        notify.reset_mock()
        broadcast.reset_mock()
        send.reset_mock()
        late_job = h8env.store.enqueue_claimed(
            kind, payload2, scope_key=uid2, owner=f'id-late-{index}',
            lease_seconds=120)
        assert await main._execute_claimed_job(late_job, mode='recovery') == {
            'status': 'skipped', 'reason': 'registration_replaced'}
        notify.assert_not_awaited()
        broadcast.assert_not_awaited()
        send.assert_not_awaited()
        assert main.get_report_store().get(main._job_report_id(late_job)) is not None
        monkeypatch.setattr(main, '_save_review_job_report', original_save)


@pytest.mark.asyncio
async def test_review_pr_and_commit_no_diff_skipped(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('review-nodiff')
    h8env.github.post_pr_comment = AsyncMock()
    h8env.github.post_commit_comment = AsyncMock()
    h8env.github.get_pr_diff = AsyncMock(return_value=None)
    h8env.github.get_commit_diff = AsyncMock(return_value=None)
    review_changes = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr(main, '_review_changes', review_changes)
    monkeypatch.setattr(main, '_notify_review', notify)
    for index, kind in enumerate((
            main.REVIEW_PR_JOB_KIND, main.REVIEW_COMMIT_JOB_KIND)):
        payload = _sample_payload(h8env, kind, reg, None)
        job = h8env.store.enqueue_claimed(
            kind, payload, scope_key=reg.user_id, owner=f'nodiff-{index}',
            lease_seconds=120)
        assert await main._execute_claimed_job(job, mode='recovery') == {
            'status': 'skipped', 'reason': 'no_diff'}
        assert main.get_report_store().get(main._job_report_id(job)) is None
    h8env.github.post_pr_comment.assert_not_awaited()
    h8env.github.post_commit_comment.assert_not_awaited()
    review_changes.assert_not_awaited()
    notify.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', [
    'review_branch', 'review_pr', 'review_commit',
])
async def test_review_unexpected_errors_bounded_retries_and_delays(
        h8env, monkeypatch, kind):
    import main
    clock = [1000.0]
    h8env.store._now = lambda: clock[0]
    monkeypatch.setattr(main, 'JOB_RETRY_DELAYS', (5.0, 30.0, 120.0))
    reg = h8env.add_registration(f'retry-{kind}')
    uid = reg.user_id
    h8env.github.get_branch_diff = AsyncMock(return_value={'files': []})
    h8env.github.get_pr_diff = AsyncMock(return_value={'files': []})
    h8env.github.get_commit_diff = AsyncMock(return_value={'files': []})
    h8env.github.post_pr_comment = AsyncMock()
    h8env.github.post_commit_comment = AsyncMock()
    monkeypatch.setattr(main, '_review_changes', AsyncMock(
        side_effect=RuntimeError('secret-token private@example.invalid')))
    payload = _sample_payload(h8env, kind, reg, None)
    job = h8env.store.enqueue_claimed(
        kind, payload, scope_key=uid, owner='retry-0', lease_seconds=120)
    job_id = job.job_id
    for attempt, (delay, expected_status) in enumerate((
            (5.0, 'pending'), (30.0, 'pending'), (120.0, 'failed')), start=1):
        assert await main._execute_claimed_job(job, mode='recovery') == {
            'status': 'failed'}
        row = h8env.store.get(job_id)
        assert row.status == expected_status
        assert row.attempts == attempt
        assert row.last_error == 'RuntimeError'
        assert 'secret-token' not in row.last_error
        if expected_status == 'pending':
            assert row.available_at == pytest.approx(clock[0] + delay)
            assert h8env.store.claim_next(
                'early', 120, kinds=(kind,), scope_keys={uid}) is None
            clock[0] += delay + 1.0
            job = h8env.store.claim_next(
                f'retry-{attempt}', 120, kinds=(kind,), scope_keys={uid})
            assert job is not None and job.job_id == job_id


@pytest.mark.asyncio
async def test_analysis_same_target_replacement_job_skips_without_report(
        h8env, monkeypatch):
    import main
    reg = h8env.add_registration('analysis-replaced')
    payload = _sample_payload(h8env, main.ANALYSIS_JOB_KIND, reg, None)
    replacement = UserRegistration(**dict(
        reg.model_dump(), notification_email='rotated@example.invalid'))
    main.user_registrations[reg.user_id] = replacement

    # Same-target replacement before the attempt is eligible and uses the
    # latest registration.
    eligible = AsyncMock(return_value={
        'status': 'completed', 'report_id': 'aaaabbbbcccc'})
    monkeypatch.setattr(main, 'analyze_error', eligible)
    before_job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND, payload, scope_key=reg.user_id,
        owner='analysis-before', lease_seconds=120)
    assert await main._execute_claimed_job(before_job, mode='recovery') == {
        'status': 'completed', 'report_id': 'aaaabbbbcccc'}
    eligible.assert_awaited_once()

    # Replacement during the in-flight analysis skips without a report.
    in_flight = UserRegistration(**dict(
        reg.model_dump(), notification_email='inflight@example.invalid'))

    async def replace_during_analysis(uid, entry, *, report_id=None):
        main.user_registrations[uid] = in_flight
        return {'status': 'skipped', 'reason': 'registration_replaced'}

    monkeypatch.setattr(main, 'analyze_error', replace_during_analysis)
    job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND, payload, scope_key=reg.user_id,
        owner='analysis-inflight', lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'skipped', 'reason': 'registration_replaced'}
    assert main.get_report_store().get(main._job_report_id(job)) is None


@pytest.mark.asyncio
async def test_error_ignored_non_repo_result_through_executor(h8env, monkeypatch):
    import main
    reg = h8env.add_registration('nonrepo-job')
    payload = _sample_payload(h8env, main.ANALYSIS_JOB_KIND, reg, None)
    monkeypatch.setattr(main, 'analyze_error', AsyncMock(
        return_value={'status': 'skipped', 'reason': 'non_repo_source'}))
    job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND, payload, scope_key=reg.user_id,
        owner='nonrepo-job', lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'skipped', 'reason': 'non_repo_source'}
    row = h8env.store.get(job.job_id)
    assert row.status == 'succeeded'
    assert row.result == {'status': 'skipped', 'reason': 'non_repo_source'}


@pytest.mark.asyncio
async def test_worker_runs_recovery_jobs_sequentially(h8env, monkeypatch):
    import main
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    monkeypatch.setattr(main, 'JOB_POLL_SECONDS', 0.01)
    monkeypatch.setattr(main, 'JOB_HEARTBEAT_SECONDS', 0.05)
    monkeypatch.setattr(main.config, 'workers', 1)
    reg = h8env.add_registration('sequential-worker')
    payload = _sample_payload(h8env, main.ANALYSIS_JOB_KIND, reg, None)
    jobs = [
        h8env.store.enqueue(
            main.ANALYSIS_JOB_KIND, payload, scope_key=reg.user_id)
        for _ in range(2)
    ]
    started = []
    finished = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocking_payload(job, *, context):
        started.append(job.job_id)
        if len(started) == 1:
            entered.set()
            await release.wait()
        finished.append(job.job_id)
        return {'status': 'completed', 'report_id': 'aaaabbbbcccc'}

    monkeypatch.setattr(main, '_execute_nonpublication_payload',
                        blocking_payload)
    loop_task = asyncio.create_task(main._job_worker_loop())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await asyncio.sleep(0.1)
        assert len(started) == 1 and finished == []
        first_id = started[0]
        other_id = next(j.job_id for j in jobs if j.job_id != first_id)
        assert h8env.store.get(other_id).status == 'pending'
        release.set()
        await _wait_until(lambda: len(finished) == 2, timeout=5)
        assert started == finished
        assert started[0] == first_id
        assert set(started) == {j.job_id for j in jobs}
    finally:
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_analysis_unexpected_errors_bounded_retries_and_delays(
        h8env, monkeypatch):
    import main
    clock = [1000.0]
    h8env.store._now = lambda: clock[0]
    monkeypatch.setattr(main, 'time', SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(main, 'JOB_RETRY_DELAYS', (5.0, 30.0, 120.0))
    reg = h8env.add_registration('analysis-bounded-retry')
    monkeypatch.setattr(main, 'analyze_error', AsyncMock(
        side_effect=RuntimeError('secret-token private@example.invalid')))
    payload = _sample_payload(h8env, main.ANALYSIS_JOB_KIND, reg, None)
    job = h8env.store.enqueue_claimed(
        main.ANALYSIS_JOB_KIND, payload, scope_key=reg.user_id,
        owner='analysis-retry-0', lease_seconds=120)
    job_id = job.job_id
    for attempt, (delay, expected_status) in enumerate((
            (5.0, 'pending'), (30.0, 'pending'), (120.0, 'failed')), start=1):
        assert await main._execute_claimed_job(job, mode='recovery') == {
            'status': 'failed'}
        row = h8env.store.get(job_id)
        assert row.status == expected_status
        assert row.attempts == attempt
        assert row.last_error == 'RuntimeError'
        assert 'secret-token' not in row.last_error
        if expected_status == 'pending':
            assert row.available_at == pytest.approx(clock[0] + delay)
            clock[0] += delay + 1.0
            job = h8env.store.claim_next(
                f'analysis-retry-{attempt}', 120,
                kinds=(main.ANALYSIS_JOB_KIND,), scope_keys={reg.user_id})
            assert job is not None and job.job_id == job_id


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', [
    'review_branch', 'review_pr', 'review_commit',
])
async def test_review_handler_internal_cancellation_static_failure(
        h8env, monkeypatch, kind):
    import main
    reg = h8env.add_registration(f'review-cancel-{kind}')
    h8env.github.get_branch_diff = AsyncMock(return_value={'files': []})
    h8env.github.get_pr_diff = AsyncMock(return_value={'files': []})
    h8env.github.get_commit_diff = AsyncMock(return_value={'files': []})
    h8env.github.post_pr_comment = AsyncMock()
    h8env.github.post_commit_comment = AsyncMock()

    async def cancel_review(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(main, '_review_changes', cancel_review)
    payload = _sample_payload(h8env, kind, reg, None)
    job = h8env.store.enqueue_claimed(
        kind, payload, scope_key=reg.user_id, owner=f'cancel-review-{kind}',
        lease_seconds=120)
    assert await main._execute_claimed_job(job, mode='recovery') == {
        'status': 'cancelled'}
    row = h8env.store.get(job.job_id)
    assert row.status == 'failed'
    assert row.last_error == 'Job cancelled'
    assert row.attempts == 1
