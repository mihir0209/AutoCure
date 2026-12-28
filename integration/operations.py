"""Restore a stopped SQLite fixture and reconcile one interrupted publication."""

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import time

from integration import workflow
from integration.drill import Drill
from integration.support import Server, emit_python, git, make_origin


_UID = 'catalog-svc'
_APPLY = f'/api/v1/fix/apply/{_UID}'


class _CrashServer(Server):
    _crash = True

    def __init__(self, ctx, drill, report_id):
        super().__init__(ctx)
        self.drill = drill
        self.report_id = report_id

    def _configure(self):
        (self.control / 'crash-after-push').write_text(self.report_id, encoding='ascii')

    def _check_exit(self, result, stopped):
        self.drill.record('publish', crash_exit=result.exit_code, crash_log=self.log.name,
                          crash_stopped=stopped)
        super()._check_exit(result, stopped)
        self.created_sha = (self.control / 'created').read_text(encoding='ascii')
        if not re.fullmatch(r'[0-9a-f]{40}', self.created_sha):
            raise ValueError('Invalid publication marker')
        self.drill.record('publish', created_sha=self.created_sha)


class _ReadOnlyServer(Server):
    """Detect even attempted retries, including calls during lifespan shutdown."""

    def __init__(self, ctx, drill, stage, retry_calls=0):
        super().__init__(ctx)
        self.drill = drill
        self.stage = stage
        self.retry_calls = retry_calls

    def _configure(self):
        (self.control / 'reject-publication').touch()

    def confirm_guard(self):
        if not (self.control / 'rejecting').is_file():
            raise RuntimeError('Missing publication guard')

    def _check_exit(self, result, stopped):
        super()._check_exit(result, stopped)
        self.confirm_guard()
        calls = self.control / 'publication-calls'
        if calls.exists():
            self.retry_calls += calls.stat().st_size
        self.drill.record(self.stage, retry_calls=self.retry_calls)
        if self.retry_calls or calls.exists():
            raise RuntimeError('Unexpected publication attempt')


def _manifest(root):
    """Include directories (even empty ones) and refuse all shared files."""
    entries = {}

    def visit(path):
        info = path.lstat()
        name = path.relative_to(root).as_posix()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError('Linked path in fixture')
        if stat.S_ISDIR(info.st_mode):
            entries[name] = (info.st_mode, None)
            for child in path.iterdir():
                visit(child)
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            with path.open('rb') as stream:
                entries[name] = (info.st_mode, hashlib.file_digest(stream, 'sha256').hexdigest())
        else:
            raise ValueError('Expected a private regular file')

    visit(root)
    return entries


def _backup_restore(ctx, drill):
    """The reference comes only from the stopped original, never from a copy."""
    app, backup = ctx.root / 'app', ctx.root / 'backup'
    drill.record('backup')
    reference = _manifest(app)
    shutil.copytree(app, backup, symlinks=True)
    copied = _manifest(backup)
    count = sum(digest is not None for _, digest in copied.values())
    drill.record('backup', backup_files=count)
    if not count or copied != reference:
        raise ValueError('Incomplete backup')

    drill.record('restore')
    app.rename(ctx.root / 'original')
    shutil.copytree(backup, app, symlinks=True)
    if _manifest(app) != reference:
        raise ValueError('Incomplete restore')


@dataclass(frozen=True)
class _Rows:
    viewer: dict
    registration: dict
    report: dict


@dataclass(frozen=True)
class _Fixture:
    origin: Path
    origin_head: bytes
    base: str
    checkout: Path
    checkout_refs: bytes
    snapshot: tuple
    detail: dict
    html: bytes
    rows: _Rows

    @property
    def report_id(self):
        return self.detail['report_id']

    @property
    def branch(self):
        return f'autocure/fix-{self.report_id}'

    @property
    def target(self):
        return hashlib.sha256(json.dumps([self.origin.as_uri(), 'main']).encode()).hexdigest()


def _read_rows(ctx):
    def read(db, query, args=()):
        url = (ctx.root / 'app' / 'data' / f'{db}.db').as_uri()
        with closing(sqlite3.connect(url + '?mode=ro', uri=True, timeout=15)) as conn:
            assert conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            conn.row_factory = sqlite3.Row
            row, = conn.execute(query, args)
            return dict(row)

    return _Rows(read('auth', 'SELECT * FROM users WHERE username=?', (_UID,)),
                 read('tokens', 'SELECT * FROM registrations'),
                 read('reports', 'SELECT * FROM reports'))


def _check_rows(ctx, fixture, rows, *, pushed=False):
    user, registration, report = rows.viewer, rows.registration, rows.report
    assert user['username'] == _UID and user['role'] == 'viewer' and user['password_hash'] and user['salt']
    assert registration['user_id'] == _UID and registration['repo_token']
    assert registration['repo_url'] == fixture.origin.as_uri() and registration['base_branch'] == 'main'
    assert report['user_id'] == _UID and report['report_id'] == fixture.report_id
    assert report['report_type'] == 'analysis' and report['publication_target'] == fixture.target
    assert report['proposals_count'] == 1 and json.loads(report['proposals_json']) == fixture.detail['proposals']
    assert report['file_name'] == fixture.detail['file_name'] == Path(report['file_name']).name
    path = ctx.root / 'app' / 'reports' / report['file_name']
    assert report['file_path'] == str(path) and path.read_text(encoding='utf-8').encode() == fixture.html
    assert report['branch_url'] == report['compare_url'] == ''
    assert report['fix_status'] == ('pushed' if pushed else 'pending')
    assert report['branch_name'] == (fixture.branch if pushed else '')
    expected = fixture.rows
    if pushed:
        expected = _Rows(expected.viewer, expected.registration,
                         dict(expected.report, fix_status='pushed', branch_name=fixture.branch))
    assert rows == expected


def _checkout_refs(checkout):
    # Include symbolic destinations, even when two refs resolve to the same SHA.
    return git(checkout, 'for-each-ref', '--format=%(refname) %(objectname) %(symref)')


def _check_git(fixture, created_sha=None):
    refs = {'refs/heads/main': fixture.base}
    if created_sha is not None:
        refs[f'refs/heads/{fixture.branch}'] = created_sha
        workflow.verify_branch(fixture.origin, fixture.base, fixture.detail)
    assert workflow._refs(fixture.origin) == refs
    assert git(fixture.origin, 'symbolic-ref', 'HEAD') == fixture.origin_head == b'refs/heads/main\n'
    assert _checkout_refs(fixture.checkout) == fixture.checkout_refs
    # An intact index can still name an unreadable object. The staged edit is
    # absent from both HEAD and the working file, so verify it independently.
    git(fixture.checkout, 'fsck', '--full', '--cache', '--no-dangling')
    assert git(fixture.checkout, 'cat-file', 'blob', ':notes.txt') == b'staged\n'
    assert workflow._snapshot(fixture.checkout) == fixture.snapshot
    for options in ((), ('--push',)):
        urls = git(fixture.checkout, 'remote', 'get-url', '--all', *options, 'origin')
        assert urls.decode().splitlines() == [fixture.origin.as_uri()]


def _check_registration(app, origin):
    user = app.http.get(f'/api/v1/user/{_UID}').raise_for_status().json()
    assert user['user_id'] == _UID and user['repo_url'] == origin.as_uri() and user['base_branch'] == 'main'


def _report_html(app, detail):
    rid = detail['report_id']
    path = f'/api/v1/reports/{rid}/view'
    if not re.fullmatch(r'[0-9a-f]{12}', rid) or detail['view_url'] != path:
        raise ValueError('Unexpected report view path')
    return app.http.get(path).raise_for_status().content


def _seed(ctx):
    source, origin = make_origin(ctx)
    clean = workflow._snapshot(source)
    origin_head = git(origin, 'symbolic-ref', 'HEAD')
    assert origin_head == clean[1] == b'refs/heads/main\n' and not clean[3]
    with Server(ctx) as app:
        app.register(_UID, origin)
        workflow._login(app, _UID)
        _check_registration(app, origin)
        checkout = app.ready(_UID)
        assert workflow._snapshot(checkout) == clean
        checkout_refs = _checkout_refs(checkout)
        assert checkout_refs
        detail = emit_python(app, _UID, source)
        assert detail['user_id'] == _UID and detail['report_type'] == 'analysis'
        assert re.fullmatch(r'[0-9a-f]{12}', detail['report_id'])
        assert detail['error_type'] == 'IndexError' and detail['source_file'] == 'processor.py'
        assert detail['line_number'] == 2 and 'Mock analysis' in detail['root_cause']
        assert detail['proposals_count'] == len(detail['proposals']) == 1
        assert detail['fix_status'] == 'pending' and detail['branch_name'] == ''
        assert detail['publishing'] is False and detail['publication_blocker'] == ''
        html = _report_html(app, detail)
        assert b'Mock analysis' in html and b'IndexError' in html
        assert workflow._snapshot(checkout) == clean

        # Preserve distinct index, worktree and untracked changes through the drill.
        (checkout / 'notes.txt').write_bytes(b'staged\n')
        git(checkout, 'add', 'notes.txt')
        (checkout / 'notes.txt').write_bytes(b'in progress\n')
        (checkout / 'untracked.txt').write_bytes(b'unrelated\n')
        dirty = workflow._snapshot(checkout)
        assert dirty[:2] == clean[:2] and dirty[2] != clean[2]
        assert dirty[3].splitlines() == [b'MM notes.txt', b'?? untracked.txt']
        fixture = _Fixture(origin, origin_head, clean[0].decode().strip(), checkout, checkout_refs, dirty,
                           detail, html, _read_rows(ctx))
        _check_rows(ctx, fixture, fixture.rows)
        _check_git(fixture)
    return fixture


def _check_live(app, fixture, *, pushed=False, publishing=False):
    workflow._login(app, _UID)
    _check_registration(app, fixture.origin)
    assert app.ready(_UID) == fixture.checkout
    expected = fixture.detail
    if pushed:
        expected = dict(expected, fix_status='pushed', branch_name=fixture.branch)
    expected = dict(expected, publishing=publishing)
    detail = app.report(_UID)
    assert detail == expected
    assert _report_html(app, detail) == fixture.html


def _job_row(ctx, report_id):
    url = (ctx.root / 'app' / 'data' / 'jobs.db').as_uri()
    with closing(sqlite3.connect(url + '?mode=ro', uri=True, timeout=15)) as conn:
        assert conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM jobs WHERE kind='publish_review' AND subject_id=?",
            (report_id,)).fetchall()
        assert len(rows) == 1
        return dict(rows[0])


def _activate_recovery(ctx, drill, fixture):
    """Simulate lease expiry so the next server recovers the durable job."""
    row = _job_row(ctx, fixture.report_id)
    assert row['status'] == 'running' and row['lease_owner']
    progress = json.loads(row['progress_json'])
    assert progress['states'] and progress['states'][-1]['tree']
    assert progress['states'][-1]['parent'] and progress['states'][-1]['message_sha256']
    url = (ctx.root / 'app' / 'data' / 'jobs.db').as_uri()
    with closing(sqlite3.connect(url + '?mode=rw', uri=True, timeout=15)) as conn, conn:
        updated = conn.execute("""
            UPDATE jobs SET lease_expires_at=0
            WHERE kind='publish_review' AND subject_id=? AND status='running'
              AND lease_owner != ''
        """, (fixture.report_id,))
        drill.record('reconcile', reconciled_rows=updated.rowcount)
        if updated.rowcount != 1:
            raise RuntimeError('Expected one running durable publication job')


def _wait_recovered(ctx, report_id, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = _job_row(ctx, report_id)
        report = _read_rows(ctx)
        if job['status'] == 'succeeded' and report.report['fix_status'] == 'pushed':
            return
        time.sleep(0.1)
    raise RuntimeError('Publication job did not recover')


def run(ctx) -> None:
    with Drill(ctx) as drill:
        fixture = _seed(ctx)
        _backup_restore(ctx, drill)
        _check_rows(ctx, fixture, _read_rows(ctx))
        _check_git(fixture)
        drill.record('publish')
        with _CrashServer(ctx, drill, fixture.report_id) as app:
            _check_live(app, fixture)
            _check_git(fixture)
            drill.record('publish', restore_verified=True)
            response = app.http.post(_APPLY, json={'report_id': fixture.report_id})
            assert response.status_code == 200
            accepted = response.json()
            assert accepted['status'] == 'queued' and accepted['branch_name'] == fixture.branch
            assert accepted['fixes_count'] == fixture.detail['proposals_count']

        sha = app.created_sha
        _check_git(fixture, sha)
        drill.record('publish', branch_verified=True)
        _check_rows(ctx, fixture, _read_rows(ctx))
        job = _job_row(ctx, fixture.report_id)
        assert job['status'] == 'running' and job['attempts'] == 1 and job['lease_owner']
        assert json.loads(job['progress_json'])['states']
        drill.record('observe')
        with _ReadOnlyServer(ctx, drill, 'observe') as observer:
            observer.confirm_guard()
            _check_live(observer, fixture, publishing=True)
            assert _job_row(ctx, fixture.report_id)['status'] == 'running'
        drill.record('observe', pending_verified=True)

        drill.record('reconcile')
        _activate_recovery(ctx, drill, fixture)
        _check_rows(ctx, fixture, _read_rows(ctx))
        _check_git(fixture, sha)
        drill.record('duplicate')
        with Server(ctx) as final:
            _wait_recovered(ctx, fixture.report_id)
            _check_live(final, fixture, pushed=True)
            duplicate = final.http.post(_APPLY, json={'report_id': fixture.report_id})
            drill.record('duplicate', duplicate_status=duplicate.status_code)
            assert duplicate.status_code == 409
            assert duplicate.json()['detail'] == 'This report already has a review branch'
            assert final.report(_UID) == dict(fixture.detail, fix_status='pushed',
                                              branch_name=fixture.branch)
        assert _job_row(ctx, fixture.report_id)['status'] == 'succeeded'
        _check_git(fixture, sha)
        _check_rows(ctx, fixture, _read_rows(ctx), pushed=True)
        ctx.note('Verified offline restore, durable publication recovery and duplicate rejection')
        drill.record('complete')
