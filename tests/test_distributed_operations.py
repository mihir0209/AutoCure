"""H5 distributed sessions, event bridge, publication locks and worker guards."""

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from auth import AuthManager, SESSION_TTL_SECONDS, User


ROOT = Path(__file__).resolve().parents[1]
REG = dict(user_id='distributed', repo_url='https://github.com/example/distributed',
           repo_token='offline-placeholder', created_at='2026-01-01T10:00:00+00:00',
           base_branch='main')


class FakeRedis:
    """Async Redis subset with the same lock script semantics."""

    def __init__(self, *, publish_error=None, set_error=None, eval_error=None, exists_error=None):
        self.locks = {}
        self.ttls = {}
        self.published = []
        self.calls = []
        self.publish_error = publish_error
        self.set_error = set_error
        self.eval_error = eval_error
        self.exists_error = exists_error

    async def publish(self, channel, data):
        self.calls.append(('publish', channel))
        if self.publish_error:
            raise self.publish_error
        self.published.append((channel, json.loads(data)))
        return 1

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
        if self.eval_error:
            raise self.eval_error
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
        if self.exists_error:
            raise self.exists_error
        return 1 if key in self.locks else 0


class FakePubSub:
    def __init__(self, messages=None, *, error=None):
        self.messages = list(messages or [])
        self.error = error
        self.subscribed = []
        self.closed = 0

    async def subscribe(self, channel):
        if self.error == 'subscribe':
            raise ConnectionError('subscribe failed')
        self.subscribed.append(channel)

    async def get_message(self, timeout=1.0):
        if self.error == 'get_message':
            raise ConnectionError('read failed')
        if self.messages:
            return self.messages.pop(0)
        await asyncio.sleep(0.005)
        return None

    async def aclose(self):
        self.closed += 1


class FakeSubscriberRedis:
    def __init__(self, pubsubs):
        self._pubsubs = list(pubsubs)
        self.pubsub_kwargs = []
        self.identity = object()
        self.marker = 'shared-client'
        self.closed = 0

    def pubsub(self, **kwargs):
        self.pubsub_kwargs.append(kwargs)
        if len(self._pubsubs) > 1:
            return self._pubsubs.pop(0)
        return self._pubsubs[0]

    async def close(self):
        self.closed += 1

    async def aclose(self):
        self.closed += 1


class FakeWebSocket:
    def __init__(self):
        self.sent = []
        self.closed = []
        self.accepted = 0

    async def accept(self):
        self.accepted += 1

    async def send_json(self, data):
        self.sent.append(data)

    async def close(self, code=1000):
        self.closed.append(code)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class _FakePGDatabase:
    def __init__(self):
        self.users = {}
        self.sessions = {}
        self.service_tokens = {}
        self.next_user_id = 1
        self.next_conn_id = 1
        self.connections = []
        self.queries = []
        self.schema_lock = threading.Lock()
        self.bootstrap_lock = threading.Lock()
        self.schema_holder = None
        self.schema_violations = 0

    def add_user(self, username, password_hash='', salt='', role='viewer', disabled=False):
        user_id = self.next_user_id
        self.next_user_id += 1
        self.users[username] = {
            'id': user_id, 'username': username, 'password_hash': password_hash,
            'salt': salt, 'role': role, 'created_at': 't', 'disabled': disabled,
        }
        return self.users[username]


class _FakePGCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        text = sql.strip()
        db = self.conn.db
        db.queries.append((self.conn.id, threading.get_ident(), text, params))
        self.rowcount = 0
        self._rows = []
        if text.startswith('SELECT pg_advisory_lock'):
            lock = db.schema_lock if 'autocure_auth_schema' in text else db.bootstrap_lock
            lock.acquire()
            if 'autocure_auth_schema' in text:
                db.schema_holder = threading.get_ident()
            return
        if text.startswith('SELECT pg_advisory_xact_lock'):
            return
        if text.startswith('SELECT pg_advisory_unlock'):
            lock = db.schema_lock if 'autocure_auth_schema' in text else db.bootstrap_lock
            if 'autocure_auth_schema' in text:
                if db.schema_holder != threading.get_ident():
                    db.schema_violations += 1
                db.schema_holder = None
            lock.release()
            return
        if text.startswith('CREATE TABLE') or text.startswith('ALTER TABLE') or text.startswith('CREATE INDEX'):
            if db.schema_holder != threading.get_ident():
                db.schema_violations += 1
            return
        if text.startswith('SELECT COUNT(*) FROM auth_users'):
            self._rows = [(len(db.users),)]
        elif text.startswith('SELECT st.service_id'):
            token = db.service_tokens.get(params[0])
            user = db.users.get(token['username']) if token else None
            self._rows = ([dict(token)]
                          if token and user and not user.get('disabled', False)
                          else [])
        elif text.startswith('DELETE FROM service_tokens WHERE service_id'):
            matches = {h: row for h, row in db.service_tokens.items()
                       if row['service_id'] == params[0]}
            for h in matches:
                db.service_tokens.pop(h, None)
            self._rows = [(h,) for h in matches]
            self.rowcount = len(matches)
        elif text.startswith('DELETE FROM service_tokens WHERE username'):
            matches = {h: row for h, row in db.service_tokens.items()
                       if row['username'] == params[0]}
            for h in matches:
                db.service_tokens.pop(h, None)
            self._rows = [(h,) for h in matches]
            self.rowcount = len(matches)
        elif text.startswith('INSERT INTO service_tokens'):
            db.service_tokens[params[0]] = {
                'token_hash': params[0], 'service_id': params[1],
                'username': params[2], 'created_at': params[3],
            }
            self.rowcount = 1
        elif text.startswith('SELECT token_hash FROM service_tokens WHERE username'):
            self._rows = sorted((h,) for h, row in db.service_tokens.items()
                                if row['username'] == params[0])
        elif text.startswith('SELECT * FROM auth_users WHERE username = %s'):
            row = db.users.get(params[0])
            self._rows = [dict(row)] if row else []
        elif text.startswith('SELECT username FROM auth_users WHERE id = %s'):
            user_id = params[0]
            exclude_admin = "username != 'admin'" in text
            found = next((u for u in db.users.values()
                          if u['id'] == user_id
                          and (not exclude_admin or u['username'] != 'admin')), None)
            self._rows = [(found['username'],)] if found else []
        elif text.startswith("SELECT 1 FROM auth_users WHERE username = %s"):
            self._rows = [(1,)] if params[0] in db.users else []
        elif text.startswith('SELECT id, username, password_hash, salt FROM auth_users'):
            self._rows = [dict(u) for u in db.users.values()
                          if u['username'] != params[0] and not u['disabled']]
        elif text.startswith('INSERT INTO auth_users'):
            username, password_hash, salt, role, created_at = params
            user_id = db.next_user_id
            db.next_user_id += 1
            db.users[username] = {
                'id': user_id, 'username': username, 'password_hash': password_hash,
                'salt': salt, 'role': role, 'created_at': created_at, 'disabled': False,
            }
            self.rowcount = 1
        elif text.startswith('UPDATE auth_users SET password_hash=%s, salt=%s, role='):
            username = params[2]
            if username in db.users:
                db.users[username].update({
                    'password_hash': params[0], 'salt': params[1], 'role': 'admin',
                    'disabled': False,
                })
            self.rowcount = 1
        elif text.startswith('UPDATE auth_users SET password_hash=%s, salt=%s WHERE id=%s'):
            user_id, password_hash, salt = params[2], params[0], params[1]
            found = next((u for u in db.users.values() if u['id'] == user_id), None)
            if found:
                found.update({'password_hash': password_hash, 'salt': salt})
            self.rowcount = 1
        elif text.startswith('UPDATE auth_users SET disabled=TRUE WHERE id=%s'):
            user_id = params[0]
            found = next((u for u in db.users.values() if u['id'] == user_id), None)
            if found:
                found['disabled'] = True
            self.rowcount = 1
        elif text.startswith('DELETE FROM auth_users WHERE id = %s'):
            user_id = params[0]
            found = next((u for u in db.users.values()
                          if u['id'] == user_id
                          and (not "username != 'admin'" in text or u['username'] != 'admin')), None)
            if found:
                db.users.pop(found['username'], None)
                self.rowcount = 1
        elif text.startswith('DELETE FROM auth_users'):
            self.rowcount = 1
        elif text.startswith('INSERT INTO auth_sessions'):
            db.sessions[params[0]] = (params[1], float(params[2]))
            self.rowcount = 1
        elif text.startswith('SELECT username, expires_at FROM auth_sessions'):
            row = db.sessions.get(params[0])
            self._rows = [{'username': row[0], 'expires_at': row[1]}] if row else []
        elif text.startswith('DELETE FROM auth_sessions WHERE expires_at <= %s'):
            now = float(params[0])
            expired = [h for h, (_, exp) in db.sessions.items() if exp <= now]
            for h in expired:
                db.sessions.pop(h, None)
            self.rowcount = len(expired)
        elif text.startswith('DELETE FROM auth_sessions WHERE token_hash = %s'):
            self.rowcount = 1 if db.sessions.pop(params[0], None) is not None else 0
        elif text.startswith('SELECT token_hash FROM auth_sessions WHERE username = %s'):
            self._rows = [(h,) for h, (u, _) in db.sessions.items() if u == params[0]]
        elif text.startswith('DELETE FROM auth_sessions WHERE username = %s'):
            keys = [h for h, (u, _) in db.sessions.items() if u == params[0]]
            for h in keys:
                db.sessions.pop(h, None)
            if 'RETURNING' in text:
                self._rows = [(h,) for h in keys]
            self.rowcount = len(keys)
        elif text.startswith('DELETE FROM auth_sessions'):
            self.rowcount = len(db.sessions)
            db.sessions.clear()
        else:
            raise AssertionError(f'Unhandled fake PG SQL: {text}')

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakePGConnection:
    def __init__(self, db):
        self.db = db
        self.id = db.next_conn_id
        db.next_conn_id += 1
        self.autocommit = False
        self.closed = False
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, cursor_factory=None):
        return _FakePGCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def _fake_pg(monkeypatch, db):
    from database import pg_auth
    cfg = SimpleNamespace(host='h', port=5432, database='d', user='u', password='p', type='postgres')
    monkeypatch.setattr(pg_auth, 'get_config',
                        lambda: SimpleNamespace(database=cfg, profile='production'))

    def connect(**kwargs):
        conn = _FakePGConnection(db)
        db.connections.append(conn)
        return conn

    monkeypatch.setattr(pg_auth.psycopg2, 'connect', connect)
    return pg_auth


# ---------------------------------------------------------------------------
# Persistent sessions and bootstrap


def test_sqlite_sessions_persist_share_hashed_rows_and_reject_invalid(tmp_path):
    db_path = tmp_path / 'auth.db'
    clock = [1000.0]
    manager = AuthManager(db_path, now=lambda: clock[0], profile='production')
    manager.create_user('alice', 'alice-pass-123', role='viewer')
    alice = manager.get_user_by_username('alice')
    token = manager.create_session(alice)
    assert token in manager._sessions and manager._sessions[token][0].username == 'alice'
    raw = sqlite3.connect(db_path)
    try:
        rows = raw.execute('SELECT token_hash, username, expires_at FROM auth_sessions').fetchall()
    finally:
        raw.close()
    assert rows == [(_hash(token), 'alice', clock[0] + SESSION_TTL_SECONDS)]
    assert token not in str(rows)

    # A second worker/process and a restart see the same database session.
    other = AuthManager(db_path, now=lambda: clock[0], profile='production')
    loaded = other.get_session(token)
    assert (loaded.id, loaded.username, loaded.role) == (alice.id, 'alice', 'viewer')
    assert loaded is not alice
    restarted = AuthManager(db_path, now=lambda: clock[0], profile='production')
    assert restarted.get_session(token).username == 'alice'
    assert restarted.get_session('') is None
    assert restarted.get_session(None) is None
    assert restarted.get_session(123) is None

    # Expiry deletes the row and mirror entry.
    clock[0] += SESSION_TTL_SECONDS
    assert manager.get_session(token) is None
    assert manager._sessions.get(token) is None
    assert not manager._sessions or token not in manager._sessions
    raw = sqlite3.connect(db_path)
    try:
        assert raw.execute('SELECT COUNT(*) FROM auth_sessions').fetchone()[0] == 0
    finally:
        raw.close()

    # Disabled users and deleted users are rejected even when a session row exists.
    token2 = manager.create_session(alice)
    with manager._conn() as conn:
        conn.execute("UPDATE users SET disabled=1 WHERE username=?", ('alice',))
        conn.commit()
    assert manager.get_session(token2) is None
    raw = sqlite3.connect(db_path)
    try:
        assert raw.execute('SELECT COUNT(*) FROM auth_sessions').fetchone()[0] == 0
    finally:
        raw.close()

    manager.create_user('bob', 'bob-pass-123', role='viewer')
    bob = manager.get_user_by_username('bob')
    token_bob = manager.create_session(bob)
    assert manager.delete_user(bob.id) is True
    assert manager.get_session(token_bob) is None
    raw = sqlite3.connect(db_path)
    try:
        assert raw.execute('SELECT COUNT(*) FROM auth_sessions').fetchone()[0] == 0
    finally:
        raw.close()


def test_sqlite_bootstrap_idempotence_rotation_and_scoped_revocation(tmp_path):
    manager = AuthManager(tmp_path / 'auth.db', profile='production')
    manager.create_user('admin', 'Old admin pass 123!', role='viewer')
    manager.create_user('legacy', 'legacy', role='viewer')
    manager.create_user('active', 'active-pass-123', role='viewer')
    admin_token = manager.create_session(manager.get_user_by_username('admin'))
    legacy_token = manager.create_session(manager.get_user_by_username('legacy'))
    active_token = manager.create_session(manager.get_user_by_username('active'))

    manager.ensure_production_bootstrap('admin', 'Strong bootstrap pass 123!')
    assert manager.get_session(admin_token) is None
    assert manager.get_session(legacy_token) is None
    assert manager.get_session(active_token).username == 'active'
    admin = manager.verify_user('admin', 'Strong bootstrap pass 123!')
    assert admin.role == 'admin'
    assert manager.verify_user('admin', 'Old admin pass 123!') is None
    assert manager.get_user_by_username('legacy').disabled is True
    with sqlite3.connect(tmp_path / 'auth.db') as raw:
        assert raw.execute('SELECT COUNT(*) FROM auth_sessions').fetchone()[0] == 1
        assert raw.execute('SELECT username FROM auth_sessions').fetchone()[0] == 'active'

    # Idempotent second startup keeps live sessions for the admin and active user.
    admin_token2 = manager.create_session(admin)
    manager.ensure_production_bootstrap('admin', 'Strong bootstrap pass 123!')
    assert manager.get_session(admin_token2).username == 'admin'
    assert manager.get_session(active_token).username == 'active'

    # Rotation revokes only the rotated admin's sessions.
    manager.ensure_production_bootstrap('admin', 'Rotated bootstrap pass 456!')
    assert manager.get_session(admin_token2) is None
    assert manager.get_session(active_token).username == 'active'
    assert manager.verify_user('admin', 'Strong bootstrap pass 123!') is None
    assert manager.verify_user('admin', 'Rotated bootstrap pass 456!').role == 'admin'


def test_sqlite_bootstrap_failure_prunes_committed_mirror_entries(tmp_path):
    manager = AuthManager(tmp_path / 'auth.db', profile='production')
    manager.create_user('admin', 'Old admin pass 123!', role='viewer')
    manager.create_user('legacy', 'legacy', role='viewer')
    manager.create_user('active', 'active-pass-123', role='viewer')
    admin_token = manager.create_session(manager.get_user_by_username('admin'))
    legacy_token = manager.create_session(manager.get_user_by_username('legacy'))
    active_token = manager.create_session(manager.get_user_by_username('active'))
    real_conn = manager._conn

    class FailOnDisable:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, sql, *args):
            if sql.startswith('UPDATE users SET disabled=1'):
                raise RuntimeError('simulated scan failure')
            return self.inner.execute(sql, *args)

        def commit(self):
            return self.inner.commit()

        def close(self):
            return self.inner.close()

    manager._conn = lambda: FailOnDisable(real_conn())
    with pytest.raises(RuntimeError, match='simulated scan failure'):
        manager.ensure_production_bootstrap('admin', 'Strong bootstrap pass 123!')
    assert admin_token not in manager._sessions
    assert legacy_token in manager._sessions and active_token in manager._sessions
    with sqlite3.connect(tmp_path / 'auth.db') as raw:
        hashes = {row[0] for row in raw.execute('SELECT token_hash FROM auth_sessions')}
    assert hashes == {_hash(legacy_token), _hash(active_token)}


def test_pg_sessions_share_hashed_rows_expiry_and_bootstrap_scoping(monkeypatch):
    from database import pg_auth
    clock = [5000.0]
    db = _FakePGDatabase()
    pg_auth = _fake_pg(monkeypatch, db)
    manager = pg_auth.PgAuthManager(now=lambda: clock[0], profile='production')
    manager.create_user('alice', 'alice-pass-123', role='viewer')
    alice = manager.get_user_by_username('alice')
    token = manager.create_session(alice)
    assert token not in db.sessions
    assert db.sessions[_hash(token)] == ('alice', clock[0] + SESSION_TTL_SECONDS)
    assert len(db.sessions) == 1

    second = pg_auth.PgAuthManager(now=lambda: clock[0], profile='production')
    loaded = second.get_session(token)
    assert (loaded.id, loaded.username, loaded.role) == (alice.id, 'alice', 'viewer')
    assert loaded is not alice
    restarted = pg_auth.PgAuthManager(now=lambda: clock[0], profile='production')
    assert restarted.get_session(token).username == 'alice'
    assert restarted.get_session('') is None
    assert restarted.get_session(None) is None
    assert restarted.get_session(123) is None

    clock[0] += SESSION_TTL_SECONDS
    assert manager.get_session(token) is None
    assert not db.sessions and not manager._sessions
    token2 = manager.create_session(alice)
    db.users['alice']['disabled'] = True
    assert manager.get_session(token2) is None
    assert not db.sessions
    db.users['alice']['disabled'] = False
    token3 = manager.create_session(alice)
    manager.create_user('bob', 'bob-pass-123', role='viewer')
    bob = manager.get_user_by_username('bob')
    token_bob = manager.create_session(bob)
    assert manager.delete_user(bob.id) is True
    assert manager.get_session(token_bob) is None
    assert manager.get_session(token3).username == 'alice'

    # Bootstrap scoping and idempotence on shared PG sessions.
    manager.create_user('admin', 'Old admin pass 123!', role='viewer')
    manager.create_user('legacy-svc', 'legacy-svc', role='viewer')
    manager.create_user('active', 'active-pass-123', role='viewer')
    admin_token = manager.create_session(manager.get_user_by_username('admin'))
    legacy_token = manager.create_session(manager.get_user_by_username('legacy-svc'))
    active_token = manager.create_session(manager.get_user_by_username('active'))
    before = len(db.queries)
    manager.ensure_production_bootstrap('admin', 'Strong bootstrap pass 123!')
    new_queries = [row for row in db.queries[before:] if row[0] is not None]
    sqls = [row[2] for row in new_queries]
    assert any("SELECT pg_advisory_lock(hashtext('autocure_bootstrap'))" == s for s in sqls)
    assert any("SELECT pg_advisory_unlock(hashtext('autocure_bootstrap'))" == s for s in sqls)
    assert manager.get_session(admin_token) is None
    assert manager.get_session(legacy_token) is None
    assert manager.get_session(active_token).username == 'active'
    assert manager.verify_user('admin', 'Strong bootstrap pass 123!').role == 'admin'
    assert manager.get_user_by_username('legacy-svc').disabled is True
    assert not any(h == _hash(admin_token) or h == _hash(legacy_token) for h in db.sessions)
    assert _hash(active_token) in db.sessions

    admin_token2 = manager.create_session(manager.get_user_by_username('admin'))
    before = len(db.queries)
    manager.ensure_production_bootstrap('admin', 'Strong bootstrap pass 123!')
    assert manager.get_session(admin_token2).username == 'admin'
    assert manager.get_session(active_token).username == 'active'
    assert not any("UPDATE auth_users SET password_hash" in row[2]
                   for row in db.queries[before:])
    manager.ensure_production_bootstrap('admin', 'Rotated bootstrap pass 456!')
    assert manager.get_session(admin_token2) is None
    assert manager.get_session(active_token).username == 'active'
    assert manager.verify_user('admin', 'Rotated bootstrap pass 456!').role == 'admin'


def test_pg_bootstrap_failure_prunes_committed_mirror_and_recovers(monkeypatch):
    db = _FakePGDatabase()
    pg_auth = _fake_pg(monkeypatch, db)
    manager = pg_auth.PgAuthManager(profile='production')
    manager.create_user('admin', 'Old admin pass 123!', role='viewer')
    manager.create_user('legacy-svc', 'legacy-svc', role='viewer')
    manager.create_user('active', 'active-pass-123', role='viewer')
    admin_token = manager.create_session(manager.get_user_by_username('admin'))
    legacy_token = manager.create_session(manager.get_user_by_username('legacy-svc'))
    active_token = manager.create_session(manager.get_user_by_username('active'))
    real_connect = pg_auth.psycopg2.connect
    original_conn = manager._conn

    class FailingCursor:
        def __init__(self, inner):
            self.inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=()):
            if sql.strip().startswith('UPDATE auth_users SET disabled=TRUE'):
                raise RuntimeError('scan failure')
            return self.inner.execute(sql, params)

        def fetchone(self):
            return self.inner.fetchone()

        def fetchall(self):
            return self.inner.fetchall()

    class FailingConnection:
        def __init__(self, inner):
            self.inner = inner

        def cursor(self, *args, **kwargs):
            return FailingCursor(self.inner.cursor(*args, **kwargs))

        def close(self):
            return self.inner.close()

    manager._conn = lambda: closing(FailingConnection(real_connect(**manager._connection)))
    with pytest.raises(RuntimeError, match='scan failure'):
        manager.ensure_production_bootstrap('admin', 'Strong bootstrap pass 123!')
    assert admin_token not in manager._sessions
    assert legacy_token in manager._sessions and active_token in manager._sessions
    assert _hash(admin_token) not in db.sessions
    assert _hash(legacy_token) in db.sessions and _hash(active_token) in db.sessions
    assert manager.verify_user('admin', 'Strong bootstrap pass 123!').role == 'admin'

    # Recovery releases the bootstrap advisory lock and finishes scoped revocation.
    manager._conn = original_conn
    manager.ensure_production_bootstrap('admin', 'Strong bootstrap pass 123!')
    assert manager.get_session(legacy_token) is None
    assert manager.get_session(active_token).username == 'active'
    assert legacy_token not in manager._sessions
    assert _hash(active_token) in db.sessions


def test_pg_schema_startup_advisory_lock_serializes_workers(monkeypatch):
    db = _FakePGDatabase()
    pg_auth = _fake_pg(monkeypatch, db)
    barrier = threading.Barrier(2)
    errors = []

    def start_worker():
        try:
            barrier.wait(timeout=5)
            pg_auth.PgAuthManager(profile='production')
        except Exception as exc:  # pragma: no cover - assertion reports details
            errors.append(exc)

    threads = [threading.Thread(target=start_worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert db.schema_violations == 0
    assert len(db.connections) == 4
    assert all(conn.closed for conn in db.connections)
    threads_seen = {row[1] for row in db.queries}
    assert len(threads_seen) == 2
    for thread_id in threads_seen:
        rows = [row for row in db.queries if row[1] == thread_id]
        sqls = [row[2] for row in rows]
        assert sqls.count("SELECT pg_advisory_lock(hashtext('autocure_auth_schema'))") == 1
        assert sqls.count("SELECT pg_advisory_unlock(hashtext('autocure_auth_schema'))") == 1
        lock_at = sqls.index("SELECT pg_advisory_lock(hashtext('autocure_auth_schema'))")
        unlock_at = sqls.index("SELECT pg_advisory_unlock(hashtext('autocure_auth_schema'))")
        schema_at = [i for i, s in enumerate(sqls)
                     if s.startswith('CREATE TABLE') or s.startswith('ALTER TABLE')]
        assert schema_at and lock_at < min(schema_at) and max(schema_at) < unlock_at
        assert any('CREATE TABLE IF NOT EXISTS auth_sessions' in s for s in sqls)


# ---------------------------------------------------------------------------
# Config, worker guards and packaging


def _load_workers_config(monkeypatch, tmp_path, *, workers=None, db_type='sqlite',
                         redis_password=None, reload_value=None):
    from config import load_config
    monkeypatch.setenv('AUTOCURE_DATA_ROOT', str(tmp_path))
    monkeypatch.setenv('AUTOCURE_PROFILE', 'trusted-local')
    monkeypatch.setenv('DB_TYPE', db_type)
    monkeypatch.setenv('AI_PROVIDER', 'mock')
    monkeypatch.setenv('PYTHON_DOTENV_DISABLED', '1')
    monkeypatch.delenv('AUTOCURE_TOKEN_KEY', raising=False)
    monkeypatch.delenv('AUTOCURE_TOKEN_KEY_PREVIOUS', raising=False)
    monkeypatch.delenv('REDIS_PASSWORD', raising=False)
    if redis_password is not None:
        monkeypatch.setenv('REDIS_PASSWORD', redis_password)
    if reload_value is None:
        monkeypatch.delenv('UVICORN_RELOAD', raising=False)
    else:
        monkeypatch.setenv('UVICORN_RELOAD', reload_value)
    if workers is None:
        monkeypatch.delenv('AUTOCURE_WORKERS', raising=False)
    else:
        monkeypatch.setenv('AUTOCURE_WORKERS', workers)
    return load_config()


def test_config_workers_bounds_guards_and_reload_conflict(monkeypatch, tmp_path):
    assert _load_workers_config(monkeypatch, tmp_path).workers == 1
    assert _load_workers_config(monkeypatch, tmp_path, workers='').workers == 1
    assert _load_workers_config(monkeypatch, tmp_path, workers=' 1 ').workers == 1
    for bad in ('0', '33', '-1', '+2', '1.5', 'abc', '1 2', '  '):
        with pytest.raises(ValueError, match='AUTOCURE_WORKERS must be between 1 and 32'):
            _load_workers_config(monkeypatch, tmp_path, workers=bad)
    with pytest.raises(ValueError, match='AUTOCURE_WORKERS>1 requires DB_TYPE=postgres'):
        _load_workers_config(monkeypatch, tmp_path, workers='2', db_type='sqlite',
                             redis_password='secret')
    with pytest.raises(ValueError, match='AUTOCURE_WORKERS>1 requires authenticated Redis'):
        _load_workers_config(monkeypatch, tmp_path, workers='2', db_type='postgres',
                             redis_password='   ')
    with pytest.raises(ValueError, match='AUTOCURE_WORKERS>1 requires authenticated Redis'):
        _load_workers_config(monkeypatch, tmp_path, workers='2', db_type='postgres')
    for reload_value in ('1', 'true', 'TRUE', 'True'):
        with pytest.raises(ValueError, match='AUTOCURE_WORKERS>1 cannot be combined with reload'):
            _load_workers_config(monkeypatch, tmp_path, workers='2', db_type='postgres',
                                 redis_password='secret', reload_value=reload_value)
    cfg = _load_workers_config(monkeypatch, tmp_path, workers=' 3 ', db_type='postgres',
                               redis_password=' secret ')
    assert cfg.workers == 3
    assert cfg.redis.password == ' secret '
    assert _load_workers_config(monkeypatch, tmp_path, workers='2', db_type='postgres',
                                redis_password='secret', reload_value='false').workers == 2


def test_worker_env_example_compose_and_verification_scrub(monkeypatch, tmp_path):
    example = (ROOT / '.env.example').read_text(encoding='utf-8')
    assert '# AUTOCURE_WORKERS=1' in example
    compose = yaml.safe_load((ROOT / 'docker-compose.yml').read_text(encoding='utf-8'))
    env = compose['services']['autocure']['environment']
    assert env['AUTOCURE_WORKERS'] == '1' and env['WEB_CONCURRENCY'] == '1'
    assert env['UVICORN_RELOAD'] == 'false'
    assert '!src/distributed.py' in (ROOT / '.dockerignore').read_text(encoding='utf-8').splitlines()

    spec = importlib.util.spec_from_file_location('verification_runner', ROOT / 'scripts/verify.py')
    verify = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verify)
    monkeypatch.setenv('autocure_workers', '8')
    monkeypatch.setenv('AUTOCURE_PROFILE', 'production')
    child = verify._child_environment(str(tmp_path))
    assert not any(key.upper() == 'AUTOCURE_WORKERS' for key in child)
    assert child['AUTOCURE_PROFILE'] == 'trusted-local'
    assert child['DB_TYPE'] == 'sqlite'


def test_uvicorn_workers_and_reload_target(monkeypatch):
    import main
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(main.uvicorn, 'run', fake_run)
    for workers, reload_value, target, reload_flag in [
        (1, 'false', main.app, False),
        (1, 'true', 'main:app', True),
        (2, 'false', 'main:app', False),
    ]:
        monkeypatch.setenv('UVICORN_RELOAD', reload_value)
        monkeypatch.setattr(main, 'get_config', lambda workers=workers: SimpleNamespace(
            server=SimpleNamespace(host='127.0.0.1', port=9292),
            workers=workers, max_ws_message_bytes=1024))
        main.main()
        args, kwargs = calls[-1]
        assert args[0] is target if target is main.app else args[0] == target
        assert kwargs['workers'] == workers
        assert kwargs['reload'] is reload_flag
        assert kwargs['ws_max_size'] == 1024
        assert kwargs['reload_dirs'] == ([str(Path(main.__file__).parent)] if reload_flag else None)


def test_subprocess_imports_main_app_with_src_on_path():
    code = ("import importlib, sys\n"
            f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
            "module = importlib.import_module('main')\n"
            "assert module.app is not None and module.main\n"
            "print('import-ok')\n")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHON_DOTENV_DISABLED='1')
    result = subprocess.run([sys.executable, '-B', '-c', code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=90)
    assert result.returncode == 0 and 'import-ok' in result.stdout, result.stderr


# ---------------------------------------------------------------------------
# Distributed helper, event bridge and subscriber


def test_distributed_helpers_and_lock_semantics():
    from distributed import (
        EVENTS_CHANNEL, PUBLISH_LOCK_PREFIX, acquire_lock, envelope, lock_exists,
        publish_event, release_lock, renew_lock, worker_origin,
    )
    assert EVENTS_CHANNEL == 'autocure:events'
    assert PUBLISH_LOCK_PREFIX == 'autocure:publish:'
    first, second = worker_origin(), worker_origin()
    assert re.fullmatch(r'[0-9a-f]{32}', first) and first != second
    assert envelope('o', 'kind', {'a': 1}) == {'origin': 'o', 'kind': 'kind', 'payload': {'a': 1}}

    assert asyncio.run(publish_event(None, first, 'kind', {})) is False
    redis = FakeRedis()
    assert asyncio.run(publish_event(redis, first, 'dashboard', {'x': 1})) is True
    channel, payload = redis.published[0]
    assert channel == EVENTS_CHANNEL
    assert payload == {'origin': first, 'kind': 'dashboard', 'payload': {'x': 1}}
    bad = FakeRedis(publish_error=RuntimeError('publish down'))
    assert asyncio.run(publish_event(bad, first, 'dashboard', {})) is False

    key = f'{PUBLISH_LOCK_PREFIX}report-1'
    assert asyncio.run(acquire_lock(None, key, 'owner')) is False
    assert asyncio.run(lock_exists(None, key)) is False
    assert asyncio.run(renew_lock(None, key, 'owner')) is False
    assert asyncio.run(release_lock(None, key, 'owner')) is False
    assert asyncio.run(lock_exists(redis, key)) is False
    assert asyncio.run(acquire_lock(redis, key, 'owner-a', ttl=300)) is True
    assert asyncio.run(lock_exists(redis, key)) is True
    assert redis.ttls[key] == 300
    assert asyncio.run(acquire_lock(redis, key, 'owner-b', ttl=300)) is False
    assert asyncio.run(renew_lock(redis, key, 'owner-b', ttl=60)) is False
    assert redis.ttls[key] == 300
    assert asyncio.run(renew_lock(redis, key, 'owner-a', ttl=60)) is True
    assert redis.ttls[key] == 60
    assert asyncio.run(release_lock(redis, key, 'owner-b')) is False
    assert key in redis.locks
    assert asyncio.run(release_lock(redis, key, 'owner-a')) is True
    assert asyncio.run(lock_exists(redis, key)) is False

    with pytest.raises(RuntimeError):
        asyncio.run(acquire_lock(FakeRedis(set_error=RuntimeError('down')), key, 'owner'))
    assert asyncio.run(renew_lock(FakeRedis(eval_error=RuntimeError('down')), key, 'owner')) is False
    assert asyncio.run(release_lock(FakeRedis(eval_error=RuntimeError('down')), key, 'owner')) is False
    assert asyncio.run(lock_exists(FakeRedis(exists_error=RuntimeError('down')), key)) is False


@pytest.mark.asyncio
async def test_event_bridge_bounds_remote_apply_and_token_hash_revocation(monkeypatch):
    import main
    from utils.models import LogEntry, WebSocketMessage
    redis = FakeRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: redis)
    manager = main.ConnectionManager()
    ws_dashboard = FakeWebSocket()
    manager.dashboard_sockets.append(ws_dashboard)
    from utils import cache
    cache_append = AsyncMock(return_value=True)
    monkeypatch.setattr(cache, 'append_service_log', cache_append)
    manager._redis_buffer = AsyncMock()

    await manager.broadcast_dashboard({'type': 'log', 'text': 'hello'})
    await asyncio.gather(*list(manager.tasks))
    assert ws_dashboard.sent[-1] == {'type': 'log', 'text': 'hello'}
    kind = redis.published[-1][1]['kind']
    assert kind == 'dashboard' and redis.published[-1][1]['origin'] == main.WORKER_ORIGIN

    service_ws = FakeWebSocket()
    manager.websockets['service-a'] = service_ws
    message = WebSocketMessage(type='error_received', user_id='service-a', payload={'a': 1})
    await manager.send_message('service-a', message)
    await asyncio.gather(*list(manager.tasks))
    assert service_ws.sent[-1] == message.model_dump(mode='json')
    payload = redis.published[-1][1]
    assert payload['kind'] == 'service_message'
    assert payload['payload'] == {'user_id': 'service-a',
                                  'message': message.model_dump(mode='json')}

    # Oversized dashboard frames are bounded locally and on the bridge.
    monkeypatch.setattr(main.config, 'max_ws_message_bytes', 128)
    await manager.broadcast_dashboard({'type': 'log', 'blob': 'z' * 5000})
    await asyncio.gather(*list(manager.tasks))
    assert ws_dashboard.sent[-1]['type'] == 'event_truncated'
    assert redis.published[-1][1]['payload']['type'] == 'event_truncated'

    # Local ingress log publishes exact sanitized payload; remote apply is local-only.
    monkeypatch.setattr(main.config, 'max_log_message_bytes', 8192)
    monkeypatch.setattr(main.config, 'max_ws_message_bytes', 8192)
    entry = LogEntry(level='ERROR', user_id='u', message='boom')
    manager.add_log('u', entry, publish=True)
    await asyncio.gather(*list(manager.tasks))
    assert cache_append.await_count == 1
    assert cache_append.await_args.args[0] == 'u'
    assert cache_append.await_args.args[1]['message'] == 'boom'
    assert manager._redis_buffer.await_count == 0
    published = redis.published[-1][1]
    assert published['kind'] == 'log'
    assert set(published['payload']) == {'user_id', 'entry'}
    stored = manager.log_buffers['u'][-1].model_dump(mode='json')
    assert published['payload'] == {'user_id': 'u', 'entry': stored}

    remote_manager = main.ConnectionManager()
    remote_manager._redis_buffer = AsyncMock()
    remote_ws = FakeWebSocket()
    remote_manager.dashboard_sockets.append(remote_ws)
    monkeypatch.setattr(main, 'manager', remote_manager)
    redis_before = list(redis.published)
    cache_before = cache_append.await_count
    await main._apply_remote_event('log', {'user_id': 'remote', 'entry': stored})
    assert cache_append.await_count == cache_before
    assert remote_manager._redis_buffer.await_count == 0
    assert remote_ws.sent == []
    assert remote_manager.log_buffers['remote'][-1].level == 'ERROR'
    assert remote_manager._has_errors['remote'] is True
    assert redis.published == redis_before
    await main._apply_remote_event('log', {'user_id': 'remote',
                                           'entry': {'level': 'NOT_A_LEVEL'}})
    await main._apply_remote_event('log', {'user_id': 5, 'entry': stored})
    await main._apply_remote_event('unknown-kind', {})
    await main._apply_remote_event('dashboard', 'not-a-dict')
    assert len(remote_manager.log_buffers['remote']) == 1

    # Revocation closes only sockets whose hashed token matches.
    old_token, new_token = 'old-token-raw', 'new-token-raw'
    old_ws, new_ws = FakeWebSocket(), FakeWebSocket()
    await remote_manager.add_dashboard(old_ws, 'user', old_token)
    await remote_manager.add_dashboard(new_ws, 'user', new_token)
    assert remote_manager.dashboard_tokens[old_ws] == _hash(old_token)
    assert old_token not in json.dumps(list(remote_manager.dashboard_tokens.values()))
    await remote_manager.close_dashboard_for_token_hashes({_hash(old_token)})
    assert old_ws.closed == [1008] and old_ws not in remote_manager.dashboard_sockets
    assert new_ws.closed == [] and new_ws in remote_manager.dashboard_sockets
    old_ws2 = FakeWebSocket()
    await remote_manager.add_dashboard(old_ws2, 'user', old_token)
    await main._apply_remote_event('close_dashboard_tokens',
                                   {'token_hashes': [_hash(old_token)]})
    assert old_ws2.closed == [1008]
    assert new_ws.closed == [] and new_ws in remote_manager.dashboard_sockets
    await main._apply_remote_event('close_dashboard_tokens', {'token_hashes': 'bad'})
    assert new_ws.closed == []


@pytest.mark.asyncio
async def test_subscriber_origin_skip_dispatch_retry_and_cleanup(monkeypatch):
    import main
    from distributed import EVENTS_CHANNEL
    from utils.models import LogEntry, WebSocketMessage
    monkeypatch.setattr(main, 'WORKER_ORIGIN', 'worker-self')
    manager = main.ConnectionManager()
    monkeypatch.setattr(main, 'manager', manager)
    dashboard_ws = FakeWebSocket()
    manager.dashboard_sockets.append(dashboard_ws)
    service_ws = FakeWebSocket()
    manager.websockets['svc'] = service_ws
    legacy_ws = FakeWebSocket()
    await manager.add_dashboard(legacy_ws, 'user', 'old-token')

    entry = LogEntry(level='ERROR', user_id='svc', message='remote boom')
    messages = [
        {'type': 'message', 'data': json.dumps({'origin': 'other', 'kind': 'dashboard',
                                                 'payload': {'type': 'hello'}})},
        {'type': 'message', 'data': json.dumps({'origin': 'worker-self', 'kind': 'dashboard',
                                                 'payload': {'type': 'skip'}})},
        {'type': 'message', 'data': '{bad-json'},
        {'type': 'message', 'data': json.dumps({'origin': 'other', 'kind': 'weird'})},
        {'type': 'message', 'data': json.dumps({'origin': 'other', 'kind': 'unknown',
                                                 'payload': {}})},
        {'type': 'message', 'data': json.dumps({'origin': 'other', 'kind': 'log',
                                                 'payload': {'user_id': 'svc',
                                                             'entry': entry.model_dump(mode='json')}})},
        {'type': 'message', 'data': json.dumps({'origin': 'other', 'kind': 'service_message',
                                                 'payload': {
                                                     'user_id': 'svc',
                                                     'message': WebSocketMessage(
                                                         type='error', user_id='svc',
                                                         payload={'x': 1}).model_dump(mode='json')}})},
        {'type': 'message', 'data': json.dumps({'origin': 'other',
                                                 'kind': 'close_dashboard_tokens',
                                                 'payload': {'token_hashes': [_hash('old-token')]}})},
    ]
    ps_bad = FakePubSub(error='get_message')
    ps = FakePubSub(messages)
    redis = FakeSubscriberRedis([ps_bad, ps])
    saved_identity, saved_marker = redis.identity, redis.marker
    monkeypatch.setattr(main, '_active_redis', lambda: redis)
    task = asyncio.create_task(main._event_subscriber())
    try:
        for _ in range(200):
            if (manager.log_buffers.get('svc') and service_ws.sent
                    and legacy_ws.closed and dashboard_ws.sent):
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert ps_bad.closed == 1 and ps.closed == 1
    assert ps_bad.subscribed == [EVENTS_CHANNEL] and ps.subscribed == [EVENTS_CHANNEL]
    assert redis.pubsub_kwargs == [{'ignore_subscribe_messages': True}] * 2
    assert dashboard_ws.sent == [{'type': 'hello'}]
    assert service_ws.sent[-1]['type'] == 'error'
    assert manager.log_buffers['svc'][-1].message == 'remote boom'
    assert legacy_ws.closed == [1008]
    assert redis.identity is saved_identity and redis.marker == saved_marker
    assert redis.closed == 0
    assert legacy_ws not in manager.dashboard_sockets


@pytest.mark.asyncio
async def test_lifespan_cancels_subscriber_before_redis_close(offline_server, monkeypatch):
    import importlib
    import main
    redis_module = importlib.import_module('database.redis_service')
    from distributed import EVENTS_CHANNEL
    ps = FakePubSub()
    fake_redis = FakeSubscriberRedis([ps])
    saved_identity, saved_marker = fake_redis.identity, fake_redis.marker
    events = []

    class FakeService:
        def __init__(self):
            self.redis = fake_redis
            self._initialized = False
            self.closed = 0

        async def initialize(self):
            self._initialized = True
            events.append('initialize')

        async def close(self):
            self.closed += 1
            events.append(('close', ps.closed))

    service = FakeService()
    monkeypatch.setattr(redis_module, 'redis_service', service)
    async with main.app.router.lifespan_context(main.app):
        for _ in range(50):
            if ps.subscribed:
                break
            await asyncio.sleep(0.01)
        assert ps.subscribed == [EVENTS_CHANNEL]
    assert service.closed == 1
    assert events[0] == 'initialize'
    assert events[1] == ('close', 1)
    assert service.redis is fake_redis
    assert fake_redis.identity is saved_identity and fake_redis.marker == saved_marker
    assert fake_redis.closed == 0
    assert ps.closed == 1


@pytest.mark.asyncio
async def test_lifespan_multi_worker_redis_fail_closed_and_success(offline_server, monkeypatch):
    import importlib
    import main
    from distributed import EVENTS_CHANNEL
    redis_module = importlib.import_module('database.redis_service')
    monkeypatch.setattr(main.config, 'workers', 2)

    class InitFails:
        redis = None
        _initialized = False

        async def initialize(self):
            raise ConnectionError('redis auth failed')

        async def close(self):
            raise AssertionError('close must not run after failed initialization')

    class NotInitialized:
        redis = None
        _initialized = False

        async def initialize(self):
            self._initialized = False

        async def close(self):
            raise AssertionError('close must not run without initialized Redis')

    class MissingClient:
        redis = None
        _initialized = False

        async def initialize(self):
            self._initialized = True

        async def close(self):
            raise AssertionError('close must not run without a client')

    for service in (InitFails(), NotInitialized(), MissingClient()):
        monkeypatch.setattr(redis_module, 'redis_service', service)
        with pytest.raises(RuntimeError,
                           match='Multi-worker startup requires authenticated Redis'):
            async with main.app.router.lifespan_context(main.app):
                pass

    ps = FakePubSub()
    fake_redis = FakeSubscriberRedis([ps])
    saved_identity, saved_marker = fake_redis.identity, fake_redis.marker
    events = []

    class ReadyService:
        def __init__(self):
            self.redis = fake_redis
            self._initialized = False

        async def initialize(self):
            self._initialized = True
            events.append('initialize')

        async def close(self):
            events.append(('close', ps.closed))

    service = ReadyService()
    monkeypatch.setattr(redis_module, 'redis_service', service)
    async with main.app.router.lifespan_context(main.app):
        for _ in range(100):
            if ps.subscribed:
                break
            await asyncio.sleep(0.01)
        assert ps.subscribed == [EVENTS_CHANNEL]
    assert events == ['initialize', ('close', 1)]
    assert service.redis is fake_redis
    assert fake_redis.identity is saved_identity and fake_redis.marker == saved_marker
    assert fake_redis.closed == 0
    assert ps.closed == 1


def test_login_logout_revocation_hashes_and_publish_failure(offline_server, monkeypatch):
    import main
    main, _, _ = offline_server
    main._auth.close_all_sessions()
    recorded = []
    original_publish = main.manager._publish
    monkeypatch.setattr(main.manager, '_publish',
                        lambda kind, payload: recorded.append((kind, payload)))
    with TestClient(main.app) as client:
        first = client.post('/login', data={'username': 'admin', 'password': 'admin'},
                            follow_redirects=False)
        assert first.status_code == 302
        old_token = client.cookies.get('session_token')
        second = client.post('/login', data={'username': 'admin', 'password': 'admin'},
                             follow_redirects=False)
        assert second.status_code == 302
        new_token = client.cookies.get('session_token')
        logout = client.post('/logout', follow_redirects=False)
        assert logout.status_code == 302
    revoked_payloads = [payload for kind, payload in recorded
                        if kind == 'close_dashboard_tokens']
    assert revoked_payloads
    assert _hash(old_token) in revoked_payloads[0]['token_hashes']
    assert _hash(new_token) not in revoked_payloads[0]['token_hashes']
    assert _hash(new_token) in revoked_payloads[-1]['token_hashes']
    serialized = json.dumps(recorded)
    assert old_token not in serialized and new_token not in serialized

    # PUBLISH failure must not turn login/logout into errors.
    monkeypatch.setattr(main.manager, '_publish', original_publish)
    monkeypatch.setattr(main, '_active_redis',
                        lambda: FakeRedis(publish_error=RuntimeError('redis down')))
    with TestClient(main.app) as client:
        login = client.post('/login', data={'username': 'admin', 'password': 'admin'},
                            follow_redirects=False)
        assert login.status_code == 302
        logout = client.post('/logout', follow_redirects=False)
        assert logout.status_code == 302


# ---------------------------------------------------------------------------
# Publication lock and multi-worker limits


def _save_proposal_for(main, tmp_path, user_id):
    from database.report_store import save_html_report
    target = main._publication_target(main.user_registrations[user_id])
    return save_html_report(
        tmp_path / f'{user_id}-{time.time_ns()}.html', 'review', user_id=user_id,
        proposals_count=1, publication_target=target,
        proposals_json=json.dumps([dict(
            target_file='processor.py', original_code='return items[index]',
            suggested_code='return None')]))


@pytest.mark.asyncio
async def test_publication_lock_shared_flags_conflict_and_cleanup(offline_server, tmp_path,
                                                                  monkeypatch):
    import main
    main, github, _ = offline_server
    fake = FakeRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    monkeypatch.setattr(main.config, 'workers', 1)
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='dist-lock', repo_url='https://github.com/example/dist-lock')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        report_id = _save_proposal_for(main, tmp_path, 'dist-lock')
        started, release = asyncio.Event(), asyncio.Event()

        async def publish(user_id, base, branch, *args, **kwargs):
            started.set()
            await asyncio.wait_for(release.wait(), timeout=5)
            return 'abc123'

        with patch.object(github, 'publish_fixes', side_effect=publish):
            first = asyncio.create_task(http.post(
                '/api/v1/repo/dist-lock/apply-fix',
                json=dict(report_id=report_id, branch_name='review/dist')))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                key = f'{main.PUBLISH_LOCK_PREFIX}{report_id}'
                assert fake.locks.get(key).startswith(main.WORKER_ORIGIN + ':')
                assert fake.locks.get(key).split(':', 1)[0] == main.WORKER_ORIGIN
                assert fake.ttls[key] == 300
                assert report_id in main._publishing_reports
                meta = (await http.get(f'/api/v1/reports/{report_id}')).json()
                assert meta['publishing'] is True
                listing = (await http.get('/api/v1/reports?user_id=dist-lock')).json()
                row = next(r for r in listing['reports'] if r['report_id'] == report_id)
                assert row['publishing'] is True
                second = await http.post('/api/v1/repo/dist-lock/apply-fix',
                                         json=dict(report_id=report_id, branch_name='review/two'))
                assert second.status_code == 409
                assert second.json()['detail'] == 'This report is already being published'
                deletion = await http.delete(f'/api/v1/reports/{report_id}')
                assert deletion.status_code == 409
                assert 'Wait for the review branch push' in deletion.json()['detail']

                report2 = _save_proposal_for(main, tmp_path, 'dist-lock')
                fake.locks[f'{main.PUBLISH_LOCK_PREFIX}{report2}'] = 'other-worker'
                assert (await http.get(f'/api/v1/reports/{report2}')).json()['publishing'] is True
                listing2 = (await http.get('/api/v1/reports?user_id=dist-lock')).json()
                assert next(r for r in listing2['reports']
                            if r['report_id'] == report2)['publishing'] is True
            finally:
                release.set()
                response = await first
            assert response.status_code == 200 and response.json()['status'] == 'queued'
            assert key not in fake.locks and report_id not in main._publishing_reports
            assert (await http.get(f'/api/v1/reports/{report_id}')).json()['publishing'] is False
            deleted = await http.delete(f'/api/v1/reports/{report_id}')
            assert deleted.status_code == 200
            assert report_id not in main._publishing_reports


@pytest.mark.asyncio
async def test_apply_post_acquire_failures_release_lock_claim_and_renewal(
        offline_server, tmp_path, monkeypatch):
    import main
    main, _, _ = offline_server
    fake = FakeRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    monkeypatch.setattr(main.config, 'workers', 1)
    renewal_tasks = []
    original_start = main._start_lock_renewal

    def capture_renewal(redis, report_id, owner=None):
        task = original_start(redis, report_id, owner)
        renewal_tasks.append(task)
        return task

    monkeypatch.setattr(main, '_start_lock_renewal', capture_renewal)
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url='http://testserver') as http:
        reg = dict(REG, user_id='dist-fail',
                   repo_url='https://github.com/example/dist-fail')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        report_id = _save_proposal_for(main, tmp_path, 'dist-fail')
        raw = ('{"report_id": "%s", "branch_name": "\\ud800"}' % report_id).encode('utf-8')
        bad_branch = await http.post('/api/v1/repo/dist-fail/apply-fix', content=raw,
                                     headers={'Content-Type': 'application/json'})
        assert bad_branch.status_code == 400
        key = f'{main.PUBLISH_LOCK_PREFIX}{report_id}'
        assert key not in fake.locks and report_id not in main._publishing_reports
        assert not renewal_tasks

        with patch.object(main, 'get_github_service', side_effect=OSError('service boom')):
            failed = await http.post('/api/v1/repo/dist-fail/apply-fix',
                                     json=dict(report_id=report_id,
                                               branch_name='review/fail'))
        assert failed.status_code == 200 and failed.json()['status'] == 'queued'
        assert key not in fake.locks and report_id not in main._publishing_reports
        assert len(renewal_tasks) == 1 and renewal_tasks[-1].done()
        assert renewal_tasks[-1].cancelled()
        jobs = main.get_job_store().list_jobs(kind=main.PUBLISH_JOB_KIND)
        job = next(j for j in jobs if j.subject_id == report_id)
        assert job.status == 'pending' and job.attempts == 1
        assert job.last_error == 'OSError'
        assert main.get_job_store().cancel(job.job_id) is True

        report_id2 = _save_proposal_for(main, tmp_path, 'dist-fail')

        class ExplodingResponse:
            def __init__(self, *args, **kwargs):
                raise UnicodeEncodeError('utf-8', 'x', 0, 1, 'bad')

        monkeypatch.setattr(main, '_PublicationResponse', ExplodingResponse)
        failed_response = await http.post('/api/v1/repo/dist-fail/apply-fix',
                                          json=dict(report_id=report_id2,
                                                    branch_name='review/response'))
        assert failed_response.status_code == 500
        key2 = f'{main.PUBLISH_LOCK_PREFIX}{report_id2}'
        assert key2 not in fake.locks and report_id2 not in main._publishing_reports
        assert len(renewal_tasks) == 2 and renewal_tasks[-1].done()
        assert renewal_tasks[-1].cancelled()
        job2 = next(j for j in main.get_job_store().list_jobs(
            kind=main.PUBLISH_JOB_KIND) if j.subject_id == report_id2)
        assert job2.status == 'cancelled'


@pytest.mark.asyncio
async def test_publication_response_failure_releases_lock_and_claim(monkeypatch):
    import main
    from distributed import acquire_lock
    fake = FakeRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    report_id = 'failed-send-report'
    key = f'{main.PUBLISH_LOCK_PREFIX}{report_id}'
    assert await acquire_lock(fake, key, main.WORKER_ORIGIN, ttl=300) is True
    main._publishing_reports.add(report_id)
    response = main._PublicationResponse(
        {'status': 'queued'}, report_id, BackgroundTasks(), lock_redis=fake, renewal_task=None)

    async def failing_send(message):
        if message['type'] == 'http.response.start':
            raise RuntimeError('client went away')

    with pytest.raises(RuntimeError, match='client went away'):
        await response({'type': 'http', 'method': 'POST'}, AsyncMock(), failing_send)
    assert key not in fake.locks
    assert report_id not in main._publishing_reports


@pytest.mark.asyncio
async def test_publication_lock_renewal_heartbeat_and_lost_owner(monkeypatch):
    import main
    from distributed import acquire_lock
    fake = FakeRedis()
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    report_id = 'renewal-report'
    key = f'{main.PUBLISH_LOCK_PREFIX}{report_id}'
    assert await acquire_lock(fake, key, main.WORKER_ORIGIN, ttl=300) is True
    monkeypatch.setattr(main, '_PUBLISH_RENEW_SECONDS', 0.01)
    task = main._start_lock_renewal(fake, report_id)
    assert task is not None
    for _ in range(100):
        if any(call[0] == 'eval' for call in fake.calls):
            break
        await asyncio.sleep(0.01)
    assert any(call[0] == 'eval' for call in fake.calls)
    assert fake.locks[key] == main.WORKER_ORIGIN and fake.ttls[key] == 300
    fake.locks[key] = 'different-owner'
    for _ in range(100):
        if task.done():
            break
        await asyncio.sleep(0.01)
    assert task.done() and fake.locks[key] == 'different-owner'
    await main._cancel_lock_renewal(task)


@pytest.mark.asyncio
async def test_publication_lock_redis_error_single_vs_multi_and_revalidation(
        offline_server, tmp_path, monkeypatch):
    import main
    main, github, _ = offline_server
    fake = FakeRedis(set_error=RuntimeError('redis down'))
    monkeypatch.setattr(main, '_active_redis', lambda: fake)
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='dist-errors',
                   repo_url='https://github.com/example/dist-errors')
        assert (await http.post('/api/v1/register', json=reg)).is_success

        monkeypatch.setattr(main.config, 'workers', 1)
        report_single = _save_proposal_for(main, tmp_path, 'dist-errors')
        single = await http.post('/api/v1/repo/dist-errors/apply-fix',
                                 json=dict(report_id=report_single,
                                           branch_name='review/single'))
        assert single.status_code == 200 and single.json()['status'] == 'queued'
        assert report_single not in main._publishing_reports
        assert not any(call[0] == 'eval' for call in fake.calls)

        monkeypatch.setattr(main.config, 'workers', 2)
        report_multi = _save_proposal_for(main, tmp_path, 'dist-errors')
        multi = await http.post('/api/v1/repo/dist-errors/apply-fix',
                                json=dict(report_id=report_multi,
                                          branch_name='review/multi'))
        assert multi.status_code == 503
        assert multi.json()['detail'] == 'Publication lock unavailable'
        assert report_multi not in main._publishing_reports
        delete_multi = await http.delete(f'/api/v1/reports/{report_multi}')
        assert delete_multi.status_code == 503
        assert delete_multi.json()['detail'] == 'Publication lock unavailable'

        # Post-acquire revalidation rejects a concurrently pushed report and releases.
        fake_ok = FakeRedis()
        monkeypatch.setattr(main, '_active_redis', lambda: fake_ok)
        monkeypatch.setattr(main.config, 'workers', 1)
        report_race = _save_proposal_for(main, tmp_path, 'dist-errors')
        original_acquire = main._acquire_publication_lock

        async def acquire_then_push(report_id, *, conflict_detail, **kwargs):
            redis = await original_acquire(report_id, conflict_detail=conflict_detail, **kwargs)
            main.get_report_store().update_branch_info(report_id, 'x', '', '', 'pushed')
            return redis

        monkeypatch.setattr(main, '_acquire_publication_lock', acquire_then_push)
        raced = await http.post('/api/v1/repo/dist-errors/apply-fix',
                                json=dict(report_id=report_race,
                                          branch_name='review/race'))
        assert raced.status_code == 409
        assert 'already has a review branch' in raced.json()['detail']
        assert f'{main.PUBLISH_LOCK_PREFIX}{report_race}' not in fake_ok.locks
        assert report_race not in main._publishing_reports

        # Delete re-fetches after acquiring and releases on a concurrent disappearance.
        report_gone = _save_proposal_for(main, tmp_path, 'dist-errors')

        async def acquire_then_delete(report_id, *, conflict_detail, **kwargs):
            redis = await original_acquire(report_id, conflict_detail=conflict_detail, **kwargs)
            main.get_report_store().delete_with_file(report_id)
            return redis

        monkeypatch.setattr(main, '_acquire_publication_lock', acquire_then_delete)
        gone = await http.delete(f'/api/v1/reports/{report_gone}')
        assert gone.status_code == 404
        assert f'{main.PUBLISH_LOCK_PREFIX}{report_gone}' not in fake_ok.locks


@pytest.mark.asyncio
async def test_multi_worker_registration_sync_converges(offline_server, tmp_path,
                                                        monkeypatch):
    import main
    main, _, _ = offline_server
    monkeypatch.setattr(main, '_active_redis', lambda: None)
    async with main.app.router.lifespan_context(main.app), AsyncClient(
            transport=ASGITransport(app=main.app), base_url='http://testserver') as http:
        reg = dict(REG, user_id='dist-missing',
                   repo_url='https://github.com/example/dist-missing')
        assert (await http.post('/api/v1/register', json=reg)).is_success
        report_id = _save_proposal_for(main, tmp_path, 'dist-missing')
        # Simulate another worker that missed the registration event, then reconcile.
        main.user_registrations.pop('dist-missing', None)
        main.user_repos.pop('dist-missing', None)
        apply_response = await http.post('/api/v1/repo/dist-missing/apply-fix',
                                         json=dict(report_id=report_id,
                                                   branch_name='review/missing'))
        assert apply_response.status_code == 404
        assert apply_response.json()['detail'] == 'User not found'
        branches = await http.get('/api/v1/repo/dist-missing/branches')
        assert branches.status_code == 404
        assert branches.json()['detail'] == 'User not found'
        await main._sync_registration_from_store('dist-missing')
        assert main.user_registrations['dist-missing'].repo_url == reg['repo_url']
        assert main.user_registrations['dist-missing'].repo_token == reg['repo_token']
        restored = await http.get('/api/v1/user/dist-missing')
        assert restored.status_code == 200 and restored.json()['repo_url'] == reg['repo_url']


def test_pg_service_token_store_parity_transactions_and_schema(monkeypatch):
    from database import pg_auth
    db = _FakePGDatabase()
    pg_auth = _fake_pg(monkeypatch, db)
    manager = pg_auth.PgAuthManager(profile='production')
    manager.create_user('alice', 'alice-pass-123', role='viewer')
    alice = manager.get_user_by_username('alice')

    before_conns = len(db.connections)
    raw, old = manager.rotate_service_token('pg-svc', 'alice')
    assert old == [] and raw.startswith('acs_')
    assert _hash(raw) in db.service_tokens
    assert raw not in str(db.service_tokens)
    record = manager.verify_service_token(raw)
    assert record.service_id == 'pg-svc' and record.username == 'alice'
    tx_conns = db.connections[before_conns:]
    assert tx_conns and any(c.commits == 1 and c.autocommit is False
                            for c in tx_conns)

    raw2, old2 = manager.rotate_service_token('pg-svc', 'alice')
    assert old2 == [_hash(raw)]
    assert manager.verify_service_token(raw) is None
    assert manager.verify_service_token(raw2).service_id == 'pg-svc'
    assert manager.revoked_service_token_hashes('alice') == [_hash(raw2)]
    db.users['alice']['disabled'] = True
    assert manager.verify_service_token(raw2) is None
    db.users['alice']['disabled'] = False

    session = manager.create_session(alice)
    before_conns = len(db.connections)
    deleted, session_hashes, service_hashes = (
        manager.delete_user_with_revoked_hashes(alice.id))
    assert deleted is True
    assert session_hashes == [_hash(session)]
    assert service_hashes == [_hash(raw2)]
    assert not db.service_tokens and not db.sessions
    assert any(c.commits == 1 and c.autocommit is False
               for c in db.connections[before_conns:])

    texts = [query[2] for query in db.queries]
    assert any('CREATE TABLE IF NOT EXISTS service_tokens' in text for text in texts)
    assert any('CREATE INDEX IF NOT EXISTS idx_service_tokens_username' in text
               for text in texts)
    assert any(text.startswith('SELECT pg_advisory_xact_lock') for text in texts)

    # Transaction rollback path: failure before any mutation rolls back/closes.
    manager.create_user('bob', 'bob-pass-123', role='viewer')
    raw_rb, _ = manager.rotate_service_token('pg-svc-rb', 'bob')
    original_connect = pg_auth.psycopg2.connect
    created = []

    class FailCursor(_FakePGCursor):
        def execute(self, sql, params=()):
            if sql.startswith('SELECT pg_advisory_xact_lock'):
                raise RuntimeError('lock failure')
            return super().execute(sql, params)

    class FailConnection(_FakePGConnection):
        def cursor(self, cursor_factory=None):
            return FailCursor(self)

    def failing_connect(**kwargs):
        connection = FailConnection(db)
        db.connections.append(connection)
        created.append(connection)
        return connection

    monkeypatch.setattr(pg_auth.psycopg2, 'connect', failing_connect)
    with pytest.raises(RuntimeError, match='lock failure'):
        manager.rotate_service_token('pg-svc-rb', 'bob')
    assert created and created[-1].rollbacks == 1
    assert created[-1].commits == 0 and created[-1].closed is True
    monkeypatch.setattr(pg_auth.psycopg2, 'connect', original_connect)
    assert manager.verify_service_token(raw_rb).service_id == 'pg-svc-rb'

    # Revoke and delete-user transaction rollback paths.
    for label, operation in (
        ('revoke', lambda: manager.revoke_service_token('pg-svc-rb')),
        ('delete', lambda: manager.delete_user_with_revoked_hashes(
            manager.get_user_by_username('bob').id)),
    ):
        created.clear()
        monkeypatch.setattr(pg_auth.psycopg2, 'connect', failing_connect)
        with pytest.raises(RuntimeError, match='lock failure'):
            operation()
        assert created and created[-1].rollbacks == 1
        assert created[-1].commits == 0 and created[-1].closed is True
        monkeypatch.setattr(pg_auth.psycopg2, 'connect', original_connect)
        assert manager.verify_service_token(raw_rb).service_id == 'pg-svc-rb'
