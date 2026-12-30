"""
PostgreSQL-backed AuthManager — same interface as auth.AuthManager.
"""

import hmac
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from contextlib import closing, contextmanager
from typing import Callable, Dict, Optional

import psycopg2
import psycopg2.extras

from auth import (
    SERVICE_TOKEN_MAX_LENGTH, SESSION_TTL_SECONDS, ServiceToken,
    _service_token_hash, hash_password, new_service_token,
    new_session_token, row_disabled, valid_service_token_format,
    verify_password,
)
from config import get_config
from runtime_profile import PROFILES, validate_bootstrap_credentials
from utils.logger import setup_colored_logger

logger = setup_colored_logger("pg_auth")


@dataclass
class User:
    id: int
    username: str
    role: str
    created_at: str
    disabled: bool = False


class PgAuthManager:
    """Cookie/session based auth backed by PostgreSQL."""

    def __init__(self, *, now: Callable[[], float] = time.time, profile: Optional[str] = None):
        resolved_profile = profile if profile is not None else getattr(get_config(), "profile", "trusted-local")
        if not isinstance(resolved_profile, str) or resolved_profile.strip() not in PROFILES:
            raise ValueError("Invalid auth profile")
        self.profile = resolved_profile.strip()
        cfg = get_config().database
        self._connection = dict(host=cfg.host, port=cfg.port, dbname=cfg.database,
                                user=cfg.user, password=cfg.password)
        self._now = now
        self._sessions: Dict[str, tuple[User, float]] = {}
        self._initialize_storage()

    def _initialize_storage(self):
        conn = psycopg2.connect(**self._connection)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_lock(hashtext('autocure_auth_schema'))")
                try:
                    self._ensure_schema()
                    self._seed_admin()
                finally:
                    cur.execute("SELECT pg_advisory_unlock(hashtext('autocure_auth_schema'))")
        finally:
            conn.close()

    def _conn(self):
        c = psycopg2.connect(**self._connection)
        c.autocommit = True
        return closing(c)

    @contextmanager
    def _tx_conn(self):
        c = psycopg2.connect(**self._connection)
        c.autocommit = False
        try:
            yield c
            c.commit()
        except Exception:
            try:
                c.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                c.close()
            except Exception:
                pass

    def _ensure_schema(self):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS auth_users (
                        id SERIAL PRIMARY KEY,
                        username TEXT UNIQUE NOT NULL,
                        password_hash TEXT NOT NULL,
                        salt TEXT NOT NULL,
                        role TEXT NOT NULL DEFAULT 'admin',
                        created_at TEXT NOT NULL
                    )
                """)
                cur.execute(
                    "ALTER TABLE auth_users ADD COLUMN IF NOT EXISTS disabled BOOLEAN NOT NULL DEFAULT FALSE"
                )
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS auth_sessions (
                        token_hash TEXT PRIMARY KEY,
                        username TEXT NOT NULL,
                        expires_at DOUBLE PRECISION NOT NULL
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS service_tokens (
                        token_hash TEXT PRIMARY KEY,
                        service_id TEXT NOT NULL UNIQUE,
                        username TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                """)
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_service_tokens_username "
                    "ON service_tokens(username)"
                )
        logger.info("PG auth schema ready")

    def _seed_admin(self):
        if self.profile != "trusted-local":
            return
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM auth_users")
                if cur.fetchone()[0] == 0:
                    self.create_user("admin", "admin", role="admin")
                    logger.info("Default admin user created (PG)")

    def create_user(self, username: str, password: str, role: str = "admin"):
        h, salt = hash_password(password)
        with self._conn() as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute(
                        "INSERT INTO auth_users (username, password_hash, salt, role, created_at) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (username, h, salt, role, datetime.now(timezone.utc).isoformat()),
                    )
                except psycopg2.errors.UniqueViolation:
                    raise ValueError(f"Username '{username}' already exists")

    def verify_user(self, username: str, password: str) -> Optional[User]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM auth_users WHERE username = %s", (username,))
                row = cur.fetchone()
        if not row or row_disabled(row):
            return None
        valid, needs_rehash = verify_password(password, row["password_hash"], row["salt"])
        if not valid:
            return None
        if needs_rehash:
            h, salt = hash_password(password)
            with self._conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE auth_users SET password_hash=%s, salt=%s WHERE id=%s",
                        (h, salt, row["id"]),
                    )
        return User(id=row["id"], username=row["username"], role=row["role"],
                    created_at=row["created_at"], disabled=row_disabled(row))

    def list_users(self) -> list[User]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM auth_users ORDER BY id")
                rows = cur.fetchall()
        return [User(id=r["id"], username=r["username"], role=r["role"], created_at=r["created_at"],
                     disabled=row_disabled(r)) for r in rows]

    def delete_user(self, user_id: int) -> bool:
        return self.delete_user_with_revoked_hashes(user_id)[0]

    def delete_user_with_revoked_hashes(
            self, user_id: int) -> tuple[bool, list[str], list[str]]:
        session_hashes: list[str] = []
        service_hashes: list[str] = []
        username = None
        with self._tx_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_advisory_xact_lock("
                    "hashtext('autocure_service_token_mutations'))"
                )
                cur.execute(
                    "SELECT username FROM auth_users "
                    "WHERE id = %s AND username != 'admin'",
                    (user_id,),
                )
                row = cur.fetchone()
                if not row:
                    return False, [], []
                username = row[0]
                cur.execute(
                    "DELETE FROM service_tokens WHERE username = %s "
                    "RETURNING token_hash",
                    (username,),
                )
                service_hashes = [r[0] for r in cur.fetchall()]
                cur.execute(
                    "DELETE FROM auth_sessions WHERE username = %s "
                    "RETURNING token_hash",
                    (username,),
                )
                session_hashes = [r[0] for r in cur.fetchall()]
                cur.execute(
                    "DELETE FROM auth_users WHERE id = %s AND username != 'admin'",
                    (user_id,),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("User deletion changed concurrently")
        if username:
            self._sessions = {
                k: v for k, v in self._sessions.items()
                if v[0].username != username
            }
        return True, session_hashes, service_hashes

    def rotate_service_token(self, service_id: str,
                             username: str) -> tuple[str, list[str]]:
        if (not isinstance(service_id, str) or not isinstance(username, str)
                or not service_id or not username
                or len(service_id) > SERVICE_TOKEN_MAX_LENGTH):
            raise ValueError("Invalid service token binding")
        raw_token = new_service_token()
        token_hash = _service_token_hash(raw_token)
        created_at = datetime.now(timezone.utc).isoformat()
        with self._tx_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_advisory_xact_lock("
                    "hashtext('autocure_service_token_mutations'))"
                )
                cur.execute(
                    "DELETE FROM service_tokens WHERE service_id = %s "
                    "RETURNING token_hash",
                    (service_id,),
                )
                old_hashes = [r[0] for r in cur.fetchall()]
                cur.execute(
                    "INSERT INTO service_tokens "
                    "(token_hash, service_id, username, created_at) "
                    "VALUES (%s, %s, %s, %s)",
                    (token_hash, service_id, username, created_at),
                )
        return raw_token, old_hashes

    def verify_service_token(self, token: str) -> Optional[ServiceToken]:
        if not valid_service_token_format(token):
            return None
        expected = _service_token_hash(token)
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT st.service_id, st.username, st.token_hash, st.created_at "
                    "FROM service_tokens st JOIN auth_users u "
                    "ON u.username = st.username "
                    "WHERE st.token_hash = %s AND u.disabled = FALSE",
                    (expected,),
                )
                row = cur.fetchone()
        if not row or not hmac.compare_digest(str(row["token_hash"]), expected):
            return None
        return ServiceToken(
            service_id=row["service_id"],
            username=row["username"],
            token_hash=row["token_hash"],
            created_at=row["created_at"],
        )

    def revoke_service_token(self, service_id: str) -> list[str]:
        if not isinstance(service_id, str) or not service_id:
            return []
        with self._tx_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_advisory_xact_lock("
                    "hashtext('autocure_service_token_mutations'))"
                )
                cur.execute(
                    "DELETE FROM service_tokens WHERE service_id = %s "
                    "RETURNING token_hash",
                    (service_id,),
                )
                return [r[0] for r in cur.fetchall()]

    def revoked_service_token_hashes(self, username: str) -> list[str]:
        if not isinstance(username, str) or not username:
            return []
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT token_hash FROM service_tokens WHERE username = %s "
                    "ORDER BY token_hash",
                    (username,),
                )
                return [row[0] for row in cur.fetchall()]

    def get_user_by_username(self, username: str) -> Optional[User]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM auth_users WHERE username = %s", (username,))
                row = cur.fetchone()
        if not row:
            return None
        return User(id=row["id"], username=row["username"], role=row["role"],
                    created_at=row["created_at"], disabled=row_disabled(row))

    def user_exists(self, username: str) -> bool:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM auth_users WHERE username = %s", (username,))
                return cur.fetchone() is not None

    def change_password(self, user_id: int, new_password: str):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT username FROM auth_users WHERE id = %s", (user_id,))
                row = cur.fetchone()
                if not row:
                    raise ValueError("User not found")
                username = row[0]
                h, salt = hash_password(new_password)
                cur.execute(
                    "UPDATE auth_users SET password_hash=%s, salt=%s WHERE id=%s",
                    (h, salt, user_id),
                )
        self.delete_user_sessions(username)

    @staticmethod
    def _hash_token(token: str) -> str:
        import hashlib
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_session(self, user: User) -> str:
        token = new_session_token()
        now = self._now()
        expires = now + SESSION_TTL_SECONDS
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM auth_sessions WHERE expires_at <= %s", (now,))
                cur.execute(
                    "INSERT INTO auth_sessions (token_hash, username, expires_at) VALUES (%s, %s, %s)",
                    (self._hash_token(token), user.username, expires),
                )
        self._sessions = {k: v for k, v in self._sessions.items() if v[1] > now}
        self._sessions[token] = (user, expires)
        return token

    def get_session(self, token: str) -> Optional[User]:
        if not isinstance(token, str) or not token:
            return None
        digest = self._hash_token(token)
        now = self._now()
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT username, expires_at FROM auth_sessions WHERE token_hash = %s", (digest,)
                )
                row = cur.fetchone()
                if not row:
                    self._sessions.pop(token, None)
                    return None
                expires = float(row["expires_at"])
                if now >= expires:
                    cur.execute("DELETE FROM auth_sessions WHERE token_hash = %s", (digest,))
                    self._sessions.pop(token, None)
                    return None
                cur.execute("SELECT * FROM auth_users WHERE username = %s", (row["username"],))
                user_row = cur.fetchone()
                if not user_row or row_disabled(user_row):
                    cur.execute("DELETE FROM auth_sessions WHERE token_hash = %s", (digest,))
                    self._sessions.pop(token, None)
                    return None
                user = User(id=user_row["id"], username=user_row["username"], role=user_row["role"],
                            created_at=user_row["created_at"], disabled=row_disabled(user_row))
        self._sessions[token] = (user, expires)
        return user

    def delete_session(self, token: str):
        self._sessions.pop(token, None)
        if not isinstance(token, str) or not token:
            return
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM auth_sessions WHERE token_hash = %s",
                            (self._hash_token(token),))

    def revoked_session_hashes(self, username: str) -> list:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT token_hash FROM auth_sessions WHERE username = %s", (username,))
                return [row[0] for row in cur.fetchall()]

    def delete_user_sessions(self, username: str):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM auth_sessions WHERE username = %s", (username,))
        self._sessions = {k: v for k, v in self._sessions.items() if v[0].username != username}

    def close_all_sessions(self):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM auth_sessions")
        self._sessions.clear()

    def ensure_production_bootstrap(self, username: str, password: str) -> None:
        username, password = validate_bootstrap_credentials(username, password)
        h, salt = hash_password(password)
        admin_changed = False
        disabled_users = []
        try:
            with self._conn() as conn:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute("SELECT pg_advisory_lock(hashtext('autocure_bootstrap'))")
                    try:
                        cur.execute("SELECT * FROM auth_users WHERE username = %s", (username,))
                        row = cur.fetchone()
                        if (row and row["role"] == "admin" and not row_disabled(row)
                                and verify_password(password, row["password_hash"], row["salt"])[0]):
                            admin_changed = False
                        else:
                            admin_changed = True
                            if row:
                                cur.execute(
                                    "UPDATE auth_users SET password_hash=%s, salt=%s, role='admin', "
                                    "disabled=FALSE WHERE username=%s", (h, salt, username)
                                )
                            else:
                                cur.execute(
                                    "INSERT INTO auth_users (username, password_hash, salt, role, disabled, "
                                    "created_at) VALUES (%s, %s, %s, 'admin', FALSE, %s)",
                                    (username, h, salt, datetime.now(timezone.utc).isoformat()),
                                )
                        if admin_changed:
                            cur.execute("DELETE FROM auth_sessions WHERE username = %s", (username,))
                        cur.execute(
                            "SELECT id, username, password_hash, salt FROM auth_users "
                            "WHERE username != %s AND disabled = FALSE", (username,)
                        )
                        rows = cur.fetchall()
                        for item in rows:
                            if verify_password(item["username"], item["password_hash"], item["salt"])[0]:
                                cur.execute("UPDATE auth_users SET disabled=TRUE WHERE id=%s", (item["id"],))
                                cur.execute("DELETE FROM auth_sessions WHERE username = %s",
                                            (item["username"],))
                                disabled_users.append(item["username"])
                    finally:
                        cur.execute("SELECT pg_advisory_unlock(hashtext('autocure_bootstrap'))")
        finally:
            revoked = set(disabled_users)
            if admin_changed:
                revoked.add(username)
            if revoked:
                self._sessions = {k: v for k, v in self._sessions.items()
                                  if v[0].username not in revoked}
