"""
Authentication module for the AutoCure dashboard.

Simple SQLite-backed user/session management with password hashing.
Creates a default ``admin / admin`` account on first run.
"""

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Optional

from config import get_config
from utils.logger import setup_colored_logger

logger = setup_colored_logger("auth")

_cfg = get_config()
_AUTH_DB = Path(_cfg.logs_path).parent / "data" / "auth.db"

SESSION_TTL_SECONDS = 28800
PASSWORD_SCHEME = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 600000
LEGACY_PBKDF2_ITERATIONS = 120000
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def hash_password(password: str, *, salt_hex: Optional[str] = None) -> tuple[str, str]:
    """Return a versioned PBKDF2 hash and its lowercase hex salt."""
    if salt_hex is None:
        salt_hex = os.urandom(32).hex()
    elif not isinstance(salt_hex, str) or not _HEX64.fullmatch(salt_hex):
        raise ValueError("Invalid salt")
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt_hex.encode("ascii"), PBKDF2_ITERATIONS
    ).hex()
    return f"{PASSWORD_SCHEME}${PBKDF2_ITERATIONS}${salt_hex}${digest}", salt_hex


def verify_password(password, stored_hash, salt_column) -> tuple[bool, bool]:
    """Verify legacy or versioned hashes; return (valid, needs_rehash)."""
    if not all(isinstance(value, str) for value in (password, stored_hash, salt_column)):
        return False, False
    prefix = f"{PASSWORD_SCHEME}$"
    if stored_hash.startswith(prefix):
        parts = stored_hash.split("$")
        if (
            len(parts) != 4
            or parts[0] != PASSWORD_SCHEME
            or parts[1] != str(PBKDF2_ITERATIONS)
            or not _HEX64.fullmatch(parts[2])
            or not _HEX64.fullmatch(parts[3])
        ):
            return False, False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), parts[2].encode("ascii"), PBKDF2_ITERATIONS
        ).hex()
        return hmac.compare_digest(digest, parts[3]), False
    if _HEX64.fullmatch(stored_hash) and _HEX64.fullmatch(salt_column):
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt_column.encode("ascii"), LEGACY_PBKDF2_ITERATIONS
        ).hex()
        return (True, True) if hmac.compare_digest(digest, stored_hash) else (False, False)
    return False, False


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


@dataclass
class User:
    id: int
    username: str
    role: str
    created_at: str


class AuthManager:
    """Cookie/session based auth backed by SQLite."""

    def __init__(self, db_path: Path = _AUTH_DB, *, now: Callable[[], float] = time.time):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._now = now
        self._sessions: Dict[str, tuple[User, float]] = {}
        self._init_db()

    # ── database ──────────────────────────────────────────

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path), timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def _init_db(self):
        conn = self._conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT    UNIQUE NOT NULL,
                password_hash TEXT    NOT NULL,
                salt          TEXT    NOT NULL,
                role          TEXT    NOT NULL DEFAULT 'admin',
                created_at    TEXT    NOT NULL
            );
        """)
        conn.commit()
        count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        conn.close()
        if count == 0:
            self.create_user("admin", "admin", role="admin")
            logger.info("Default admin user created")

    # ── password hashing ──────────────────────────────────

    # ── user CRUD ─────────────────────────────────────────

    def create_user(self, username: str, password: str, role: str = "admin"):
        h, salt = hash_password(password)
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO users (username, password_hash, salt, role, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (username, h, salt, role, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            raise ValueError(f"Username '{username}' already exists")
        finally:
            conn.close()

    def verify_user(self, username: str, password: str) -> Optional[User]:
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            if not row:
                return None
            valid, needs_rehash = verify_password(password, row["password_hash"], row["salt"])
            if not valid:
                return None
            if needs_rehash:
                h, salt = hash_password(password)
                conn.execute(
                    "UPDATE users SET password_hash=?, salt=? WHERE id=?",
                    (h, salt, row["id"]),
                )
                conn.commit()
            return User(id=row["id"], username=row["username"], role=row["role"], created_at=row["created_at"])
        finally:
            conn.close()

    def list_users(self) -> list[User]:
        conn = self._conn()
        rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        conn.close()
        return [User(id=r["id"], username=r["username"], role=r["role"], created_at=r["created_at"]) for r in rows]

    def delete_user(self, user_id: int) -> bool:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT username FROM users WHERE id = ? AND username != 'admin'", (user_id,)
            ).fetchone()
            if not row:
                return False
            cur = conn.execute(
                "DELETE FROM users WHERE id = ? AND username != 'admin'", (user_id,)
            )
            conn.commit()
            deleted = cur.rowcount == 1
            username = row["username"]
        finally:
            conn.close()
        if deleted:
            self.delete_user_sessions(username)
        return deleted

    def get_user_by_username(self, username: str) -> Optional[User]:
        conn = self._conn()
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        conn.close()
        if not row:
            return None
        return User(id=row["id"], username=row["username"], role=row["role"], created_at=row["created_at"])

    def user_exists(self, username: str) -> bool:
        conn = self._conn()
        row = conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone()
        conn.close()
        return row is not None

    def change_password(self, user_id: int, new_password: str):
        conn = self._conn()
        try:
            row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise ValueError("User not found")
            h, salt = hash_password(new_password)
            conn.execute("UPDATE users SET password_hash=?, salt=? WHERE id=?", (h, salt, user_id))
            conn.commit()
            username = row["username"]
        finally:
            conn.close()
        self.delete_user_sessions(username)

    # ── sessions (in-memory) ──────────────────────────────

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


# ── singleton ─────────────────────────────────────────────

_mgr: Optional[AuthManager] = None


def get_auth_manager() -> AuthManager:
    global _mgr
    if _mgr is None:
        cfg = get_config()
        if cfg.database.type == "postgres":
            from database.pg_auth import PgAuthManager
            _mgr = PgAuthManager()
        else:
            _mgr = AuthManager()
    return _mgr
