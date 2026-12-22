"""Real exception → saved proposal → restart → explicit review branch → restart."""

from contextlib import closing
import hashlib
import json
import os
import sqlite3

from integration.support import Server, emit_python, git, make_origin, wait_for


def _refs(origin):
    lines = git(origin, 'for-each-ref', '--format=%(refname) %(objectname)').decode().splitlines()
    return dict(line.split() for line in lines)


def verify_branch(origin, base, detail):
    """Compare the actual Git objects to the proposal shown before publication."""
    ref = f"refs/heads/autocure/fix-{detail['report_id']}"
    sha = git(origin, 'rev-parse', '--verify', ref).decode().strip()
    assert _refs(origin) == {'refs/heads/main': base, ref: sha}
    assert git(origin, 'rev-list', '--parents', '-1', sha).decode().split() == [sha, base]
    assert git(origin, 'diff', '--name-only', base, sha) == b'processor.py\n'
    proposal, = detail['proposals']
    assert proposal['target_file'] == 'processor.py' and proposal['line_number'] == 2
    assert proposal['original_code'] == 'return data[0]'
    assert proposal['suggested_code'] != proposal['original_code']
    expected = b'def pick(data):\n    ' + proposal['suggested_code'].encode() + b'\n'
    assert git(origin, 'show', f'{sha}:processor.py') == expected
    assert git(origin, 'ls-tree', base, 'processor.py').split()[0] == git(
        origin, 'ls-tree', sha, 'processor.py').split()[0]


def _snapshot(path):
    return (git(path, 'rev-parse', 'HEAD'), git(path, 'symbolic-ref', 'HEAD'),
            git(path, 'ls-files', '--stage'), git(path, 'status', '--porcelain=v1', '-uall'),
            {p.name: p.read_bytes() for p in path.iterdir() if p.is_file()})


def _login(app, uid):
    response = app.http.post('/login', data={'username': uid, 'password': uid})
    assert response.status_code == 302 and response.headers['location'] == '/'
    assert app.http.get('/reports').status_code == 200


def _verify_rows(ctx, origin, detail):
    """Look outside the application's factories to detect unintended fallback."""
    uid, rid = detail['user_id'], detail['report_id']
    postgres = ctx.lane == 'postgres'

    def row(db, query, key):
        if postgres:
            import psycopg2
            conn = psycopg2.connect(host='127.0.0.1', port=os.environ['DB_PORT'],
                                    user=os.environ['DB_USER'], password=os.environ['DB_PASSWORD'],
                                    dbname='ac_workflow', connect_timeout=3)
            query = query.replace('?', '%s')
        else:
            url = (ctx.root / 'app' / 'data' / f'{db}.db').as_uri()
            conn = sqlite3.connect(url + '?mode=ro', uri=True)
        with closing(conn), closing(conn.cursor()) as cursor:
            cursor.execute(query, (key,))
            result, = cursor.fetchall()
            return result

    users, tokens, reports = (('auth_users', 'token_registrations', 'store_reports') if postgres
                              else ('users', 'registrations', 'reports'))
    assert row('auth', f'SELECT role FROM {users} WHERE username=?', uid) == ('viewer',)
    assert row('tokens', f'SELECT repo_url,base_branch FROM {tokens} WHERE user_id=?', uid) == (
        origin.as_uri(), 'main')
    owner, target, proposals, status, branch = row(
        'reports', f'SELECT user_id,publication_target,proposals_json,fix_status,branch_name '
                   f'FROM {reports} WHERE report_id=?', rid)
    assert target == hashlib.sha256(json.dumps([origin.as_uri(), 'main']).encode()).hexdigest()
    assert owner == uid and json.loads(proposals) == detail['proposals']
    assert status == 'pushed' and branch == f'autocure/fix-{rid}'


def run(ctx):
    source, origin = make_origin(ctx)
    uid = 'catalog-svc'
    source_state = _snapshot(source)
    base = source_state[0].decode().strip()
    with Server(ctx) as app:
        app.register(uid, origin)
        _login(app, uid)
        checkout = app.ready(uid)
        clean = _snapshot(checkout)
        assert clean == source_state
        detail = emit_python(app, uid, source)
        rid = detail['report_id']
        assert detail['error_type'] == 'IndexError' and detail['source_file'] == 'processor.py'
        assert detail['line_number'] == 2 and 'Mock analysis' in detail['root_cause']
        assert detail['proposals_count'] == len(detail['proposals']) == 1
        assert detail['fix_status'] == 'pending' and not detail['publication_blocker']
        html = app.http.get(detail['view_url']).raise_for_status().content
        assert b'Mock analysis' in html and b'IndexError' in html
        assert _snapshot(checkout) == clean and _refs(origin) == {'refs/heads/main': base}
        ctx.note(f'Exception analyzed: {rid}; source, checkout and remote unchanged')

    endpoint = f'/api/v1/fix/apply/{uid}'
    with Server(ctx) as app:
        _login(app, uid)
        assert app.ready(uid) == checkout and _snapshot(checkout) == clean
        assert app.report(uid) == detail
        assert app.http.get(detail['view_url']).raise_for_status().content == html
        (checkout / 'notes.txt').write_bytes(b'staged\n')
        git(checkout, 'add', 'notes.txt')
        (checkout / 'notes.txt').write_bytes(b'work in progress\n')
        (checkout / 'untracked.txt').write_bytes(b'unrelated\n')
        dirty = _snapshot(checkout)
        assert app.http.post(endpoint, json={'report_id': rid, 'branch_name': 'main'}).status_code == 400
        assert _refs(origin) == {'refs/heads/main': base}
        queued = app.http.post(endpoint, json={'report_id': rid}).raise_for_status().json()
        assert queued['status'] == 'queued' and queued['branch_name'] == f'autocure/fix-{rid}'

        def published():
            state = app.detail(rid)
            assert state['fix_status'] != 'failed', state
            return not state['publishing'] and state['fix_status'] == 'pushed'

        wait_for(published)
        verify_branch(origin, base, detail)
        refs = _refs(origin)
        assert _snapshot(checkout) == dirty
        ctx.note(f'After restart: reviewed bytes verified on {queued["branch_name"]}; base {base}')

    with Server(ctx) as app:
        assert app.ready(uid) == checkout
        persisted = app.detail(rid)
        assert persisted['fix_status'] == 'pushed' and not persisted['publishing']
        assert persisted['branch_name'] == queued['branch_name']
        assert app.http.post(endpoint, json={'report_id': rid}).status_code == 409
    assert _refs(origin) == refs and _snapshot(checkout) == dirty and _snapshot(source) == source_state
    _verify_rows(ctx, origin, detail)
    ctx.note('Second restart: duplicate rejected, checkout preserved, backend rows verified')
