"""Focused H1 checks for password hashing, sessions, cookies and revocation."""

import hashlib
import re
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from auth import (
    AuthManager,
    PBKDF2_ITERATIONS,
    PASSWORD_SCHEME,
    SESSION_TTL_SECONDS,
    User,
    hash_password,
    verify_password,
)


def legacy_hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 120000).hex()


def cookie_header(response):
    values = response.headers.get_list("set-cookie")
    return next(value for value in values if value.startswith("session_token="))


def test_hash_password_fixed_vectors_and_validation():
    password = "correct horse battery staple"
    salt = "00" * 32
    stored, returned_salt = hash_password(password, salt_hex=salt)
    expected = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 600000).hex()
    assert returned_salt == salt
    assert stored == f"{PASSWORD_SCHEME}$600000${salt}${expected}"
    assert PBKDF2_ITERATIONS == 600000
    assert verify_password(password, stored, "ff" * 32) == (True, False)
    assert verify_password(password, stored, "") == (True, False)
    assert verify_password("wrong", stored, salt) == (False, False)

    password2 = "pässwörd"
    salt2 = "0123456789abcdef" * 4
    stored2, returned2 = hash_password(password2, salt_hex=salt2)
    expected2 = hashlib.pbkdf2_hmac("sha256", password2.encode("utf-8"), salt2.encode("ascii"), 600000).hex()
    assert returned2 == salt2 and stored2 == f"{PASSWORD_SCHEME}$600000${salt2}${expected2}"
    assert stored2.endswith(expected2)
    generated, random_salt = hash_password(password)
    assert re.fullmatch(r"[0-9a-f]{64}", random_salt)
    expected_random = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), random_salt.encode("ascii"), 600000
    ).hex()
    assert generated == f"{PASSWORD_SCHEME}$600000${random_salt}${expected_random}"

    for bad in ("", "00", "0" * 63, "A" * 64, "g" * 64, 7):
        with pytest.raises(ValueError, match="Invalid salt"):
            hash_password(password, salt_hex=bad)


def test_verify_password_legacy_malformed_and_non_strings():
    password = "legacy password"
    salt = "12" * 32
    legacy = legacy_hash(password, salt)
    assert verify_password(password, legacy, salt) == (True, True)
    assert verify_password("wrong", legacy, salt) == (False, False)
    assert verify_password(password, legacy, "34" * 32) == (False, False)

    for bad_hash, bad_salt in [
        (None, salt), (legacy, None), (123, salt), (legacy, 45),
        ("", salt), ("abc", salt), (legacy.upper(), salt), (legacy + "00", salt),
        ("sha256$1$" + legacy, salt),
        (f"{PASSWORD_SCHEME}$120000${salt}${legacy}", salt),
        (f"{PASSWORD_SCHEME}$600000${salt}$zz", salt),
        (f"{PASSWORD_SCHEME}$600000${salt}", salt),
        (f"other$600000${salt}${legacy}", salt),
    ]:
        assert verify_password(password, bad_hash, bad_salt) == (False, False)


def _fixed_hash(password: str) -> tuple[str, str]:
    return hash_password(password, salt_hex="ab" * 32)


def test_sqlite_legacy_upgrade_not_on_wrong_password_and_no_write_for_new(tmp_path):
    manager = AuthManager(tmp_path / "auth.db")
    manager.create_user("legacy-user", "legacy-pass")
    legacy_salt = "11" * 32
    legacy_digest = legacy_hash("legacy-pass", legacy_salt)
    with manager._conn() as conn:
        conn.execute("UPDATE users SET password_hash=?, salt=? WHERE username=?", (legacy_digest, legacy_salt, "legacy-user"))
        conn.commit()
    assert manager.verify_user("legacy-user", "wrong") is None
    with manager._conn() as conn:
        row = conn.execute("SELECT password_hash, salt FROM users WHERE username=?", ("legacy-user",)).fetchone()
    assert (row["password_hash"], row["salt"]) == (legacy_digest, legacy_salt)

    user = manager.verify_user("legacy-user", "legacy-pass")
    assert user and user.username == "legacy-user"
    with manager._conn() as conn:
        row = conn.execute("SELECT password_hash, salt FROM users WHERE username=?", ("legacy-user",)).fetchone()
    assert row["password_hash"].startswith(f"{PASSWORD_SCHEME}$600000$")
    assert verify_password("legacy-pass", row["password_hash"], row["salt"]) == (True, False)

    manager.create_user("new-user", "new-pass")
    with manager._conn() as conn:
        before = conn.execute("SELECT password_hash, salt FROM users WHERE username=?", ("new-user",)).fetchone()
    assert manager.verify_user("new-user", "new-pass").username == "new-user"
    with manager._conn() as conn:
        after = conn.execute("SELECT password_hash, salt FROM users WHERE username=?", ("new-user",)).fetchone()
    assert (before["password_hash"], before["salt"]) == (after["password_hash"], after["salt"])


def test_sqlite_sessions_expiry_revocation_and_change_password(tmp_path):
    clock = [1000.0]
    manager = AuthManager(tmp_path / "auth.db", now=lambda: clock[0])
    manager.create_user("user-a", "password-a")
    manager.create_user("user-b", "password-b")
    user_a = manager.verify_user("user-a", "password-a")
    user_b = manager.verify_user("user-b", "password-b")
    token_a1 = manager.create_session(user_a)
    token_b = manager.create_session(user_b)
    assert manager.get_session(token_a1) == user_a

    clock[0] += SESSION_TTL_SECONDS - 1
    assert manager.get_session(token_a1) == user_a and manager.get_session(token_b) == user_b
    clock[0] += 1
    assert manager.get_session(token_a1) is None and manager.get_session(token_b) is None
    assert token_a1 not in manager._sessions and token_b not in manager._sessions

    # create_session purges an expired entry without a prior get_session lookup.
    clock[0] = 2000.0
    expired_a = manager.create_session(user_a)
    active_b = manager.create_session(user_b)
    clock[0] += SESSION_TTL_SECONDS
    assert manager.get_session(active_b) is None
    fresh_b = manager.create_session(user_b)
    assert expired_a not in manager._sessions and fresh_b in manager._sessions
    assert manager.get_session(fresh_b) == user_b

    # delete_user_sessions removes every active session for the target user only.
    clock[0] = 5000.0
    token_a2 = manager.create_session(user_a)
    token_a3 = manager.create_session(user_a)
    token_b2 = manager.create_session(user_b)
    manager.delete_user_sessions("user-a")
    assert manager.get_session(token_a2) is None and manager.get_session(token_a3) is None
    assert manager.get_session(token_b2) == user_b
    manager.delete_session(token_b2)
    assert manager.get_session(token_b2) is None

    token_a4 = manager.create_session(user_a)
    token_b3 = manager.create_session(user_b)
    manager.close_all_sessions()
    assert manager.get_session(token_a4) is None and manager.get_session(token_b3) is None

    clock[0] = 6000.0
    token_old1 = manager.create_session(user_a)
    token_old2 = manager.create_session(user_a)
    token_other = manager.create_session(user_b)
    with manager._conn() as conn:
        before = conn.execute("SELECT password_hash, salt FROM users WHERE id=?", (user_a.id,)).fetchone()
    manager.change_password(user_a.id, "new-password-a")
    assert manager.get_session(token_old1) is None and manager.get_session(token_old2) is None
    assert manager.get_session(token_other) == user_b
    with manager._conn() as conn:
        after = conn.execute("SELECT password_hash, salt FROM users WHERE id=?", (user_a.id,)).fetchone()
    assert (before["password_hash"], before["salt"]) != (after["password_hash"], after["salt"])
    assert after["password_hash"].startswith(f"{PASSWORD_SCHEME}$600000$")
    assert verify_password("new-password-a", after["password_hash"], after["salt"]) == (True, False)
    assert manager.verify_user("user-a", "new-password-a").username == "user-a"
    assert manager.verify_user("user-a", "password-a") is None
    with pytest.raises(ValueError, match="User not found"):
        manager.change_password(99999, "anything")
    assert manager.get_session(token_other) == user_b


def test_sqlite_delete_user_revokes_sessions_and_protects_admin(tmp_path):
    manager = AuthManager(tmp_path / "auth.db")
    manager.create_user("victim", "victim-pass")
    manager.create_user("other", "other-pass")
    victim = manager.verify_user("victim", "victim-pass")
    other = manager.verify_user("other", "other-pass")
    admin = manager.get_user_by_username("admin")
    token = manager.create_session(victim)
    admin_token = manager.create_session(admin)
    other_token = manager.create_session(other)
    assert manager.delete_user(victim.id) is True
    assert manager.get_session(token) is None
    assert manager.get_session(admin_token) == admin
    assert manager.get_session(other_token) == other
    assert manager.delete_user(victim.id) is False
    assert manager.delete_user(99999) is False
    assert manager.delete_user(admin.id) is False
    assert manager.get_session(admin_token) == admin and manager.get_session(other_token) == other


class _FakePgDB:
    """Shared in-memory auth tables behind fake PG connections."""

    def __init__(self):
        self.sessions = {}
        self.users = {}
        self.service_tokens = {}

    def add_user(self, username, *, role="viewer", id=1, created_at="now", disabled=False):
        row = {
            "id": id,
            "username": username,
            "password_hash": "",
            "salt": "",
            "role": role,
            "created_at": created_at,
            "disabled": disabled,
        }
        self.users[username] = row
        return row


class _FakeCursor:
    def __init__(self, conn, dict_cursor):
        self.conn = conn
        self.dict_cursor = dict_cursor
        self.rowcount = 0
        self._row = None
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.conn.queries.append((sql, params))
        self.rowcount = 0
        self._row = None
        self._rows = []
        db = self.conn.db
        if sql.startswith("SELECT pg_advisory_lock") or sql.startswith("SELECT pg_advisory_unlock") or sql.startswith("SELECT pg_advisory_xact_lock"):
            return
        if sql.startswith("SELECT st.service_id"):
            token = db.service_tokens.get(params[0])
            user = db.users.get(token["username"]) if token else None
            if token and user and not user.get("disabled", False):
                self._row = dict(token)
            return
        if sql.startswith("DELETE FROM service_tokens WHERE service_id"):
            matches = {h: row for h, row in db.service_tokens.items()
                       if row["service_id"] == params[0]}
            for h in matches:
                db.service_tokens.pop(h, None)
            self._rows = [(h,) for h in matches]
            self.rowcount = len(matches)
            return
        if sql.startswith("DELETE FROM service_tokens WHERE username"):
            matches = {h: row for h, row in db.service_tokens.items()
                       if row["username"] == params[0]}
            for h in matches:
                db.service_tokens.pop(h, None)
            self._rows = [(h,) for h in matches]
            self.rowcount = len(matches)
            return
        if sql.startswith("INSERT INTO service_tokens"):
            db.service_tokens[params[0]] = {
                "token_hash": params[0], "service_id": params[1],
                "username": params[2], "created_at": params[3],
            }
            self.rowcount = 1
            return
        if sql.startswith("SELECT token_hash FROM service_tokens WHERE username"):
            self._rows = sorted((h,) for h, row in db.service_tokens.items()
                                if row["username"] == params[0])
            return
        if sql.startswith("SELECT * FROM auth_users"):
            row = db.users.get(params[0]) if params else None
            if (row is None and self.conn.user_row
                    and (not params or self.conn.user_row.get("username") == params[0])):
                row = self.conn.user_row
            self._row = dict(row) if row else None
        elif sql.startswith("SELECT username FROM auth_users"):
            self._row = self.conn.username_row
        elif sql.startswith("UPDATE auth_users"):
            self.rowcount = 1
        elif sql.startswith("DELETE FROM auth_users"):
            self.rowcount = self.conn.delete_rowcount
        elif sql.startswith("DELETE FROM auth_sessions WHERE expires_at <= %s"):
            now = params[0]
            expired = [h for h, (_, exp) in db.sessions.items() if exp <= now]
            for h in expired:
                db.sessions.pop(h, None)
            self.rowcount = len(expired)
        elif sql.startswith("INSERT INTO auth_sessions"):
            db.sessions[params[0]] = (params[1], params[2])
            self.rowcount = 1
        elif sql.startswith("SELECT username, expires_at FROM auth_sessions"):
            row = db.sessions.get(params[0])
            self._row = {"username": row[0], "expires_at": row[1]} if row else None
        elif sql.startswith("DELETE FROM auth_sessions WHERE token_hash"):
            self.rowcount = 1 if db.sessions.pop(params[0], None) is not None else 0
        elif sql.startswith("SELECT token_hash FROM auth_sessions WHERE username"):
            self._rows = [(h,) for h, (u, _) in db.sessions.items() if u == params[0]]
        elif sql.startswith("DELETE FROM auth_sessions WHERE username"):
            keys = [h for h, (u, _) in db.sessions.items() if u == params[0]]
            for h in keys:
                db.sessions.pop(h, None)
            if "RETURNING" in sql:
                self._rows = [(h,) for h in keys]
            self.rowcount = len(keys)
        elif sql.startswith("DELETE FROM auth_sessions"):
            self.rowcount = len(db.sessions)
            db.sessions.clear()

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._rows)


class _FakeConnection:
    def __init__(self, *, user_row=None, username_row=None, delete_rowcount=1, db=None):
        self.db = db if db is not None else _FakePgDB()
        self.user_row = dict(user_row) if user_row else None
        if self.user_row and "username" in self.user_row:
            self.db.users.setdefault(self.user_row["username"], dict(self.user_row))
        self.username_row = username_row
        self.delete_rowcount = delete_rowcount
        self.queries = []
        self.closed = False
        self.autocommit = True
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, cursor_factory=None):
        return _FakeCursor(self, cursor_factory is not None)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def _fake_pg_manager(monkeypatch, now=lambda: 1000.0, conn=None, db=None):
    from database import pg_auth
    if db is None:
        db = conn.db if conn is not None else _FakePgDB()
    cfg = SimpleNamespace(host="h", port=5432, database="d", user="u", password="p")
    monkeypatch.setattr(pg_auth, "get_config", lambda: SimpleNamespace(database=cfg))
    monkeypatch.setattr(pg_auth.PgAuthManager, "_ensure_schema", lambda self: None)
    monkeypatch.setattr(pg_auth.PgAuthManager, "_seed_admin", lambda self: None)
    lock_conn = _FakeConnection(db=db)
    monkeypatch.setattr(pg_auth.psycopg2, "connect", lambda **kw: lock_conn)
    manager = pg_auth.PgAuthManager(now=now)
    if conn is None:
        conn = _FakeConnection(db=db)
    _bind_conn(manager, conn)
    return manager


def _bind_conn(manager, conn):
    manager._conn = lambda: closing(conn)

    @contextmanager
    def tx():
        conn.autocommit = False
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    manager._tx_conn = tx


def _same_user(loaded, expected):
    return (loaded is not None and loaded.id == expected.id
            and loaded.username == expected.username and loaded.role == expected.role)


def test_pg_sessions_and_hashes_share_contract(monkeypatch):
    from auth import User
    clock = [2000.0]
    db = _FakePgDB()
    db.add_user("pg-user", id=1, role="viewer", created_at="now")
    db.add_user("pg-other", id=2, role="viewer", created_at="now")
    manager = _fake_pg_manager(monkeypatch, now=lambda: clock[0], db=db)
    user = User(1, "pg-user", "viewer", "now")
    other = User(2, "pg-other", "viewer", "now")
    token = manager.create_session(user)
    assert _same_user(manager.get_session(token), user)
    clock[0] += SESSION_TTL_SECONDS - 1
    assert _same_user(manager.get_session(token), user)
    clock[0] += 1
    assert manager.get_session(token) is None
    token2 = manager.create_session(user)
    token2b = manager.create_session(user)
    other_token = manager.create_session(other)
    manager.delete_user_sessions("pg-user")
    assert manager.get_session(token2) is None and manager.get_session(token2b) is None
    assert _same_user(manager.get_session(other_token), other)
    token3 = manager.create_session(user)
    manager.delete_session(token3)
    assert manager.get_session(token3) is None
    token4 = manager.create_session(user)
    token5 = manager.create_session(other)
    manager.close_all_sessions()
    assert manager.get_session(token4) is None and manager.get_session(token5) is None
    # create_session purges a stale entry without a prior get_session lookup.
    clock[0] = 3000.0
    stale = manager.create_session(user)
    other_live = manager.create_session(other)
    clock[0] += SESSION_TTL_SECONDS
    assert manager.get_session(other_live) is None
    fresh = manager.create_session(other)
    assert stale not in manager._sessions and fresh in manager._sessions
    assert len(db.sessions) == 1

    legacy_salt = "22" * 32
    legacy = legacy_hash("pg-pass", legacy_salt)
    row = {"id": 7, "username": "pg-user", "password_hash": legacy, "salt": legacy_salt, "role": "viewer", "created_at": "t"}
    conn = _FakeConnection(user_row=row)
    manager = _fake_pg_manager(monkeypatch, conn=conn)
    result = manager.verify_user("pg-user", "pg-pass")
    assert result.id == 7 and result.username == "pg-user"
    assert conn.autocommit is True
    select = next((sql, params) for sql, params in conn.queries if sql.startswith("SELECT * FROM auth_users"))
    assert "%s" in select[0] and select[1] == ("pg-user",)
    update = next((sql, params) for sql, params in conn.queries if sql.startswith("UPDATE auth_users"))
    assert "%s" in update[0] and update[1][2] == 7
    assert update[1][0].startswith(f"{PASSWORD_SCHEME}$600000$")
    assert re.fullmatch(r"[0-9a-f]{64}", update[1][1])
    assert verify_password("pg-pass", update[1][0], update[1][1]) == (True, False)
    assert conn.commits == 0  # PG connection is autocommit; no explicit commit call.

    # Current-format valid hash must not issue a DB write.
    current_hash, current_salt = _fixed_hash("pg-pass")
    row2 = {**row, "password_hash": current_hash, "salt": current_salt}
    conn2 = _FakeConnection(user_row=row2)
    manager2 = _fake_pg_manager(monkeypatch, conn=conn2)
    assert manager2.verify_user("pg-user", "pg-pass").id == 7
    assert manager2.verify_user("pg-user", "wrong") is None
    assert not any(sql.startswith("UPDATE auth_users") for sql, _ in conn2.queries)


def test_pg_change_password_and_delete_user_revoke_sessions(monkeypatch):
    from auth import User
    db = _FakePgDB()
    db.add_user("victim", id=9, role="viewer", created_at="t")
    db.add_user("other", id=10, role="viewer", created_at="t")
    db.add_user("admin", id=1, role="admin", created_at="t")
    manager = _fake_pg_manager(monkeypatch, db=db)
    victim = User(9, "victim", "viewer", "t")
    other = User(10, "other", "viewer", "t")
    admin = User(1, "admin", "admin", "t")
    token = manager.create_session(victim)
    other_token = manager.create_session(other)
    conn = _FakeConnection(db=db, username_row=("victim",), delete_rowcount=1)
    _bind_conn(manager, conn)
    manager.change_password(9, "new-pg-pass")
    assert manager.get_session(token) is None and _same_user(manager.get_session(other_token), other)
    select = next((sql, params) for sql, params in conn.queries if sql.startswith("SELECT username FROM auth_users"))
    assert "%s" in select[0] and select[1] == (9,)
    update = next((sql, params) for sql, params in conn.queries if sql.startswith("UPDATE auth_users"))
    assert "%s" in update[0] and update[1][2] == 9
    assert update[1][0].startswith(f"{PASSWORD_SCHEME}$600000$")
    assert re.fullmatch(r"[0-9a-f]{64}", update[1][1])
    assert verify_password("new-pg-pass", update[1][0], update[1][1]) == (True, False)
    assert conn.commits == 0

    token2 = manager.create_session(victim)
    conn2 = _FakeConnection(db=db, username_row=("victim",), delete_rowcount=1)
    _bind_conn(manager, conn2)
    assert manager.delete_user(9) is True
    assert manager.get_session(token2) is None and _same_user(manager.get_session(other_token), other)
    delete_select = next((sql, params) for sql, params in conn2.queries
                         if sql.startswith("SELECT username FROM auth_users"))
    delete_query = next((sql, params) for sql, params in conn2.queries
                        if sql.startswith("DELETE FROM auth_users"))
    assert "%s" in delete_select[0] and delete_select[1] == (9,)
    assert "username != 'admin'" in delete_select[0] and "username != 'admin'" in delete_query[0]
    assert "%s" in delete_query[0] and delete_query[1] == (9,)
    assert conn2.commits == 1 and conn2.rollbacks == 0
    assert any(sql.startswith("SELECT pg_advisory_xact_lock") for sql, _ in conn2.queries)

    admin_token = manager.create_session(admin)
    conn3 = _FakeConnection(db=db, username_row=None, delete_rowcount=0)
    _bind_conn(manager, conn3)
    assert manager.delete_user(1) is False
    assert _same_user(manager.get_session(admin_token), admin) and _same_user(manager.get_session(other_token), other)
    assert not any(sql.startswith("DELETE FROM auth_users") for sql, _ in conn3.queries)
    admin_select = next((sql, params) for sql, params in conn3.queries
                        if sql.startswith("SELECT username FROM auth_users"))
    assert "%s" in admin_select[0] and "username != 'admin'" in admin_select[0] and admin_select[1] == (1,)

    conn4 = _FakeConnection(db=db, username_row=None, delete_rowcount=0)
    _bind_conn(manager, conn4)
    assert manager.delete_user(999) is False
    assert _same_user(manager.get_session(other_token), other) and _same_user(manager.get_session(admin_token), admin)
    assert not any(sql.startswith("DELETE FROM auth_users") for sql, _ in conn4.queries)
    missing_select = next((sql, params) for sql, params in conn4.queries
                          if sql.startswith("SELECT username FROM auth_users"))
    assert "%s" in missing_select[0] and missing_select[1] == (999,)

    conn5 = _FakeConnection(db=db, username_row=None)
    manager._conn = lambda: closing(conn5)
    with pytest.raises(ValueError, match="User not found"):
        manager.change_password(999, "x")
    assert _same_user(manager.get_session(other_token), other) and _same_user(manager.get_session(admin_token), admin)


def _login(client, username="admin", password="admin"):
    return client.post("/login", data={"username": username, "password": password}, follow_redirects=False)


def test_http_login_rotation_logout_and_signup_cookie_contract(offline_server):
    main, _, _ = offline_server
    with TestClient(main.app) as first, TestClient(main.app) as second:
        response = _login(first)
        assert response.status_code == 302
        header = cookie_header(response)
        assert "HttpOnly" in header and "SameSite=lax" in header
        assert f"Max-Age={SESSION_TTL_SECONDS}" in header and "Path=/" in header
        old_cookie = first.cookies.get("session_token")
        assert main._auth.get_session(old_cookie) is not None

        second_response = _login(second)
        assert second_response.status_code == 302
        new_cookie = second.cookies.get("session_token")
        assert main._auth.get_session(old_cookie) is None
        assert main._auth.get_session(new_cookie) is not None
        unauthorized = first.get("/", follow_redirects=False)
        assert unauthorized.status_code in (302, 303, 307)
        assert "/login" in unauthorized.headers.get("location", "")

        logout = second.post("/logout", follow_redirects=False)
        assert logout.status_code == 302
        logout_header = cookie_header(logout)
        assert "Path=/" in logout_header and main._auth.get_session(new_cookie) is None
        assert logout.cookies.get("session_token") in (None, "")

    username = "h1-viewer"
    with TestClient(main.app) as client:
        response = client.post("/signup", data={"username": username, "password": "viewer-pass"},
                               follow_redirects=False)
        assert response.status_code == 302
        header = cookie_header(response)
        assert "HttpOnly" in header and "SameSite=lax" in header
        assert f"Max-Age={SESSION_TTL_SECONDS}" in header and "Path=/" in header
        user = main._auth.get_user_by_username(username)
        assert user and user.role == "viewer"
        token = client.cookies.get("session_token")
        assert main._auth.get_session(token) == user
        main._auth.delete_user(user.id)


def test_http_expired_cookie_is_unauthenticated_with_injected_clock(offline_server, monkeypatch, tmp_path):
    main, _, _ = offline_server
    clock = [5000.0]
    manager = AuthManager(tmp_path / "expiry-auth.db", now=lambda: clock[0])
    monkeypatch.setattr(main, "_auth", manager)
    with TestClient(main.app) as client:
        response = _login(client)
        assert response.status_code == 302
        token = client.cookies.get("session_token")
        assert manager.get_session(token) is not None
        clock[0] += SESSION_TTL_SECONDS
        assert manager.get_session(token) is None
        redirected = client.get("/", follow_redirects=False)
        assert redirected.status_code in (302, 303, 307)
        assert "/login" in redirected.headers.get("location", "")
