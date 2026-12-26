"""
PostgreSQL-backed AuthManager — same interface as auth.AuthManager.
"""

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from contextlib import closing
from typing import Callable, Dict, Optional

import psycopg2
import psycopg2.extras

from auth import SESSION_TTL_SECONDS, hash_password, new_session_token, row_disabled, verify_password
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
        self._ensure_schema()
        self._seed_admin()

    def _conn(self):
        c = psycopg2.connect(**self._connection)
        c.autocommit = True
        return closing(c)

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
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT username FROM auth_users WHERE id = %s AND username != 'admin'",
                    (user_id,),
                )
                row = cur.fetchone()
                if not row:
                    return False
                username = row[0]
                cur.execute(
                    "DELETE FROM auth_users WHERE id = %s AND username != 'admin'",
                    (user_id,),
                )
                deleted = cur.rowcount == 1
        if deleted:
            self.delete_user_sessions(username)
        return deleted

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

    # Sessions remain in-memory
    def _purge_expired(self):
        now = self._now()
        for token, (_, expiry) in list(self._sessions.items()):
            if now >= expiry:
                self._sessions.pop(token, None)

    def create_session(self, user: User) -> str:
        self._purge_expired()
        token = new_session_token()
        self._sessions[token] = (user, self._now() + SESSION_TTL_SECONDS)
        return token

    def get_session(self, token: str) -> Optional[User]:
        entry = self._sessions.get(token)
        if entry is None:
            return None
        user, expiry = entry
        if self._now() >= expiry:
            self._sessions.pop(token, None)
            return None
        return user

    def delete_session(self, token: str):
        self._sessions.pop(token, None)

    def delete_user_sessions(self, username: str):
        for token, (user, _) in list(self._sessions.items()):
            if user.username == username:
                self._sessions.pop(token, None)

    def close_all_sessions(self):
        self._sessions.clear()

    def ensure_production_bootstrap(self, username: str, password: str) -> None:
        username, password = validate_bootstrap_credentials(username, password)
        h, salt = hash_password(password)
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM auth_users WHERE username = %s", (username,))
                row = cur.fetchone()
                if row:
                    cur.execute(
                        "UPDATE auth_users SET password_hash=%s, salt=%s, role='admin', disabled=FALSE "
                        "WHERE username=%s",
                        (h, salt, username),
                    )
                else:
                    cur.execute(
                        "INSERT INTO auth_users (username, password_hash, salt, role, disabled, created_at) "
                        "VALUES (%s, %s, %s, 'admin', FALSE, %s)",
                        (username, h, salt, datetime.now(timezone.utc).isoformat()),
                    )
                cur.execute(
                    "SELECT id, username, password_hash, salt FROM auth_users WHERE username != %s",
                    (username,),
                )
                rows = cur.fetchall()
                for item in rows:
                    if verify_password(item[1], item[2], item[3])[0]:
                        cur.execute("UPDATE auth_users SET disabled=TRUE WHERE id=%s", (item[0],))
        self.close_all_sessions()
