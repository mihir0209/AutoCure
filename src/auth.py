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
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Optional

from config import get_config
from runtime_profile import PROFILES, validate_bootstrap_credentials
from utils.logger import setup_colored_logger

logger = setup_colored_logger("auth")

_cfg = get_config()
_AUTH_DB = Path(_cfg.logs_path).parent / "data" / "auth.db"

SESSION_TTL_SECONDS = 28800
SERVICE_TOKEN_PREFIX = "acs_"
SERVICE_TOKEN_MAX_LENGTH = 128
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


def new_service_token() -> str:
    return SERVICE_TOKEN_PREFIX + secrets.token_urlsafe(32)


def _service_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def valid_service_token_format(token) -> bool:
    return (
        isinstance(token, str)
        and token.startswith(SERVICE_TOKEN_PREFIX)
        and len(token) <= SERVICE_TOKEN_MAX_LENGTH
        and not any(ch.isspace() for ch in token)
    )


@dataclass
class User:
    id: int
    username: str
    role: str
    created_at: str
    disabled: bool = False


@dataclass
class ServiceToken:
    service_id: str
    username: str
    token_hash: str
    created_at: str


def row_disabled(row) -> bool:
    try:
        return bool(row["disabled"])
    except (KeyError, IndexError, TypeError):
        return False


class AuthManager:
    """Cookie/session based auth backed by SQLite."""

    def __init__(self, db_path: Path = _AUTH_DB, *, now: Callable[[], float] = time.time,
                 profile: Optional[str] = None):
        resolved_profile = profile if profile is not None else getattr(get_config(), "profile", "trusted-local")
        if not isinstance(resolved_profile, str) or resolved_profile.strip() not in PROFILES:
            raise ValueError("Invalid auth profile")
        self.profile = resolved_profile.strip()
        self.db_path = db_path
        self._now = now
        self._sessions: Dict[str, tuple[User, float]] = {}
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    # ── database ──────────────────────────────────────────

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path), timeout=10)
        c.row_factory = sqlite3.Row
        return c

    @contextmanager
    def _tx_conn(self):
        c = sqlite3.connect(
            str(self.db_path), timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA busy_timeout=10000")
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.execute("COMMIT")
        except Exception:
            try:
                c.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            try:
                c.close()
            except Exception:
                pass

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
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token_hash TEXT PRIMARY KEY,
                username   TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS service_tokens (
                token_hash TEXT PRIMARY KEY,
                service_id TEXT NOT NULL UNIQUE,
                username   TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_service_tokens_username
                ON service_tokens(username);
        """)
        conn.commit()
        if "disabled" not in {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}:
            conn.execute("ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
            conn.commit()
        count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        conn.close()
        if count == 0 and self.profile == "trusted-local":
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
            if not row or row_disabled(row):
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
            return User(id=row["id"], username=row["username"], role=row["role"],
                        created_at=row["created_at"], disabled=row_disabled(row))
        finally:
            conn.close()

    def list_users(self) -> list[User]:
        conn = self._conn()
        rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        conn.close()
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
            row = conn.execute(
                "SELECT username FROM users WHERE id = ? AND username != 'admin'",
                (user_id,),
            ).fetchone()
            if not row:
                return False, [], []
            username = row["username"]
            service_rows = conn.execute(
                "DELETE FROM service_tokens WHERE username = ? RETURNING token_hash",
                (username,),
            ).fetchall()
            service_hashes = [r["token_hash"] for r in service_rows]
            session_rows = conn.execute(
                "DELETE FROM auth_sessions WHERE username = ? RETURNING token_hash",
                (username,),
            ).fetchall()
            session_hashes = [r["token_hash"] for r in session_rows]
            cur = conn.execute(
                "DELETE FROM users WHERE id = ? AND username != 'admin'",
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
            rows = conn.execute(
                "DELETE FROM service_tokens WHERE service_id = ? RETURNING token_hash",
                (service_id,),
            ).fetchall()
            old_hashes = [r["token_hash"] for r in rows]
            conn.execute(
                "INSERT INTO service_tokens "
                "(token_hash, service_id, username, created_at) "
                "VALUES (?, ?, ?, ?)",
                (token_hash, service_id, username, created_at),
            )
        return raw_token, old_hashes

    def verify_service_token(self, token: str) -> Optional[ServiceToken]:
        if not valid_service_token_format(token):
            return None
        expected = _service_token_hash(token)
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT st.service_id, st.username, st.token_hash, st.created_at "
                "FROM service_tokens st JOIN users u ON u.username = st.username "
                "WHERE st.token_hash = ? "
                "AND (u.disabled IS NULL OR u.disabled = 0)",
                (expected,),
            ).fetchone()
        finally:
            conn.close()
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
            rows = conn.execute(
                "DELETE FROM service_tokens WHERE service_id = ? RETURNING token_hash",
                (service_id,),
            ).fetchall()
            return [r["token_hash"] for r in rows]

    def revoked_service_token_hashes(self, username: str) -> list[str]:
        if not isinstance(username, str) or not username:
            return []
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT token_hash FROM service_tokens WHERE username = ? "
                "ORDER BY token_hash",
                (username,),
            ).fetchall()
        finally:
            conn.close()
        return [row["token_hash"] for row in rows]

    def get_user_by_username(self, username: str) -> Optional[User]:
        conn = self._conn()
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        conn.close()
        if not row:
            return None
        return User(id=row["id"], username=row["username"], role=row["role"],
                    created_at=row["created_at"], disabled=row_disabled(row))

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

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_session(self, user: User) -> str:
        token = new_session_token()
        now = self._now()
        expires = now + SESSION_TTL_SECONDS
        conn = self._conn()
        try:
            conn.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO auth_sessions (token_hash, username, expires_at) VALUES (?, ?, ?)",
                (self._hash_token(token), user.username, expires),
            )
            conn.commit()
        finally:
            conn.close()
        self._sessions = {k: v for k, v in self._sessions.items() if v[1] > now}
        self._sessions[token] = (user, expires)
        return token

    def get_session(self, token: str) -> Optional[User]:
        if not isinstance(token, str) or not token:
            return None
        digest = self._hash_token(token)
        now = self._now()
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT username, expires_at FROM auth_sessions WHERE token_hash = ?", (digest,)
            ).fetchone()
            if not row:
                self._sessions.pop(token, None)
                return None
            expires = float(row["expires_at"])
            if now >= expires:
                conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (digest,))
                conn.commit()
                self._sessions.pop(token, None)
                return None
            user_row = conn.execute(
                "SELECT * FROM users WHERE username = ?", (row["username"],)
            ).fetchone()
            if not user_row or row_disabled(user_row):
                conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (digest,))
                conn.commit()
                self._sessions.pop(token, None)
                return None
            user = User(id=user_row["id"], username=user_row["username"], role=user_row["role"],
                        created_at=user_row["created_at"], disabled=row_disabled(user_row))
        finally:
            conn.close()
        self._sessions[token] = (user, expires)
        return user

    def delete_session(self, token: str):
        self._sessions.pop(token, None)
        if not isinstance(token, str) or not token:
            return
        conn = self._conn()
        try:
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (self._hash_token(token),))
            conn.commit()
        finally:
            conn.close()

    def revoked_session_hashes(self, username: str) -> list:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT token_hash FROM auth_sessions WHERE username = ?", (username,)
            ).fetchall()
            return [row["token_hash"] for row in rows]
        finally:
            conn.close()

    def delete_user_sessions(self, username: str):
        conn = self._conn()
        try:
            conn.execute("DELETE FROM auth_sessions WHERE username = ?", (username,))
            conn.commit()
        finally:
            conn.close()
        self._sessions = {k: v for k, v in self._sessions.items() if v[0].username != username}

    def close_all_sessions(self):
        conn = self._conn()
        try:
            conn.execute("DELETE FROM auth_sessions")
            conn.commit()
        finally:
            conn.close()
        self._sessions.clear()

    def ensure_production_bootstrap(self, username: str, password: str) -> None:
        username, password = validate_bootstrap_credentials(username, password)
        h, salt = hash_password(password)
        conn = self._conn()
        admin_changed = False
        disabled_users = []
        try:
            row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            if (row and row["role"] == "admin" and not row_disabled(row)
                    and verify_password(password, row["password_hash"], row["salt"])[0]):
                admin_changed = False
            else:
                admin_changed = True
                if row:
                    conn.execute(
                        "UPDATE users SET password_hash=?, salt=?, role='admin', disabled=0 WHERE username=?",
                        (h, salt, username),
                    )
                else:
                    conn.execute(
                        "INSERT INTO users (username, password_hash, salt, role, disabled, created_at) "
                        "VALUES (?, ?, ?, 'admin', 0, ?)",
                        (username, h, salt, datetime.now(timezone.utc).isoformat()),
                    )
                conn.commit()
            if admin_changed:
                conn.execute("DELETE FROM auth_sessions WHERE username=?", (username,))
                conn.commit()
            rows = conn.execute(
                "SELECT id, username, password_hash, salt FROM users "
                "WHERE username != ? AND disabled = 0", (username,)
            ).fetchall()
            for item in rows:
                if verify_password(item[1], item[2], item[3])[0]:
                    conn.execute("UPDATE users SET disabled=1 WHERE id=?", (item[0],))
                    conn.execute("DELETE FROM auth_sessions WHERE username=?", (item[1],))
                    conn.commit()
                    disabled_users.append(item[1])
        finally:
            conn.close()
            revoked = set(disabled_users)
            if admin_changed:
                revoked.add(username)
            if revoked:
                self._sessions = {k: v for k, v in self._sessions.items()
                                  if v[0].username not in revoked}


# ── singleton ─────────────────────────────────────────────

_mgr: Optional[AuthManager] = None


def get_auth_manager(profile: Optional[str] = None) -> AuthManager:
    global _mgr
    requested = profile if profile is not None else getattr(get_config(), "profile", "trusted-local")
    if not isinstance(requested, str) or requested.strip() not in PROFILES:
        raise ValueError("Invalid auth profile")
    requested = requested.strip()
    if _mgr is None:
        cfg = get_config()
        if cfg.database.type == "postgres":
            from database.pg_auth import PgAuthManager
            _mgr = PgAuthManager(profile=requested)
        else:
            _mgr = AuthManager(profile=requested)
    elif getattr(_mgr, "profile", None) != requested:
        raise ValueError("Auth manager profile mismatch")
    return _mgr
