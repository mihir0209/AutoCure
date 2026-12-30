"""
SQLite Token Store for the Self-Healing Software System v2.0

Stores user registrations and repository tokens in SQLite. Repository/access
tokens are encrypted at rest with the H3 authenticated token cipher; legacy
Base64 rows are migrated on read.
"""

import sqlite3
from contextlib import closing
import base64
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any

from config import get_config
from token_crypto import TokenCipher, TokenCryptoError, resolve_cipher
from utils.logger import setup_colored_logger

logger = setup_colored_logger("token_store")

# ─── Database path ───
_cfg = get_config()
DB_DIR = Path(_cfg.logs_path).parent / "data"
DB_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DB_DIR / "tokens.db"


def _legacy_decode_token(encoded: str) -> str:
    """Decode a pre-H3 Base64 token for one-time migration only."""
    if not encoded:
        return ""
    try:
        return base64.b64decode(encoded.encode("ascii")).decode("utf-8")
    except Exception:
        return encoded  # Legacy raw value fallback used by pre-H3 stores


class TokenStore:
    """SQLite-backed store for user registrations and encrypted PAT tokens."""

    def __init__(self, db_path: Path = DB_PATH, *, profile: Optional[str] = None,
                 cipher: Optional[TokenCipher] = None):
        resolved = profile if profile is not None else getattr(get_config(), "profile", "trusted-local")
        if not isinstance(resolved, str) or resolved.strip() not in ("production", "trusted-local"):
            raise ValueError("Invalid token profile")
        self.profile = resolved.strip()
        self._cipher = cipher
        self.db_path = db_path
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self):
        with closing(self._conn()) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS registrations (
                    user_id      TEXT PRIMARY KEY,
                    email        TEXT DEFAULT '',
                    repo_url     TEXT DEFAULT '',
                    repo_token   TEXT DEFAULT '',
                    base_branch  TEXT DEFAULT 'main',
                    notification_email TEXT DEFAULT NULL,
                    owner        TEXT DEFAULT '',
                    created_at   TEXT DEFAULT (datetime('now'))
                )
            """)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(registrations)").fetchall()]
            if "owner" not in cols:
                conn.execute("ALTER TABLE registrations ADD COLUMN owner TEXT DEFAULT ''")
            conn.commit()
        logger.info(f"Token store initialized: {self.db_path}")

    def _cipher_for(self) -> TokenCipher:
        if self._cipher is None:
            cfg = get_config()
            self._cipher = resolve_cipher(
                self.profile, getattr(cfg, "token_key", ""),
                getattr(cfg, "token_key_previous", ""),
                self.db_path.parent / "token.key",
            )
        return self._cipher

    def _encode_for_save(self, token: Optional[str]) -> str:
        if token is None or token == "":
            return ""
        if not isinstance(token, str):
            raise TokenCryptoError("Token encryption failed")
        return self._cipher_for().encrypt(token)

    def save_registration(
        self,
        user_id: str,
        email: str = "",
        repo_url: str = "",
        repo_token: str = "",
        base_branch: str = "main",
        notification_email: Optional[str] = None,
        owner: str = "",
        created_at: Optional[str] = None,
    ):
        """Insert or update a user registration with encrypted token."""
        encoded_token = self._encode_for_save(repo_token)
        with closing(self._conn()) as conn:
            conn.execute("""
                INSERT INTO registrations (user_id, email, repo_url, repo_token, base_branch, notification_email, owner, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))
                ON CONFLICT(user_id) DO UPDATE SET
                    email = excluded.email,
                    repo_url = excluded.repo_url,
                    repo_token = excluded.repo_token,
                    base_branch = excluded.base_branch,
                    notification_email = excluded.notification_email,
                    owner = excluded.owner
            """, (user_id, email, repo_url, encoded_token, base_branch, notification_email, owner, created_at))
            conn.commit()

    def create_registration(
        self,
        user_id: str,
        email: str = "",
        repo_url: str = "",
        repo_token: str = "",
        base_branch: str = "main",
        notification_email: Optional[str] = None,
        owner: str = "",
        created_at: Optional[str] = None,
    ) -> bool:
        """Insert a registration only if the ID is absent (cross-worker conflict check)."""
        encoded_token = self._encode_for_save(repo_token)
        with closing(self._conn()) as conn:
            try:
                cur = conn.execute(
                    """INSERT INTO registrations
                           (user_id, email, repo_url, repo_token, base_branch,
                            notification_email, owner, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))""",
                    (user_id, email, repo_url, encoded_token, base_branch,
                     notification_email, owner, created_at),
                )
            except sqlite3.IntegrityError:
                conn.rollback()
                return False
            conn.commit()
            return cur.rowcount == 1

    def get_registration(self, user_id: str) -> Optional[Dict[str, Any]]:
        """Get a single user registration with decrypted token."""
        with closing(self._conn()) as conn:
            row = conn.execute(
                "SELECT * FROM registrations WHERE user_id = ?", (user_id,)
            ).fetchone()
            if not row:
                return None
            return self._row_to_dict(row, conn)

    def get_all_registrations(self) -> Dict[str, Dict[str, Any]]:
        """Load all registrations with decrypted tokens."""
        result = {}
        with closing(self._conn()) as conn:
            rows = conn.execute("SELECT * FROM registrations").fetchall()
            for row in rows:
                d = self._row_to_dict(row, conn)
                result[d["user_id"]] = d
        return result

    def get_registrations_by_owner(self, owner: str) -> Dict[str, Dict[str, Any]]:
        """Load registrations belonging to a specific owner."""
        result = {}
        with closing(self._conn()) as conn:
            rows = conn.execute(
                "SELECT * FROM registrations WHERE owner = ?", (owner,)
            ).fetchall()
            for row in rows:
                d = self._row_to_dict(row, conn)
                result[d["user_id"]] = d
        return result

    def delete_registration(self, user_id: str):
        """Delete a user registration."""
        with closing(self._conn()) as conn:
            result = conn.execute("DELETE FROM registrations WHERE user_id = ?", (user_id,))
            conn.commit()
            return result.rowcount == 1

    def count(self) -> int:
        with closing(self._conn()) as conn:
            return conn.execute("SELECT COUNT(*) FROM registrations").fetchone()[0]

    def _row_to_dict(self, row: sqlite3.Row, conn: sqlite3.Connection) -> Dict[str, Any]:
        d = dict(row)
        stored = d.get("repo_token", "") or ""
        if not stored:
            d["repo_token"] = ""
            return d
        if TokenCipher.is_encrypted(stored):
            d["repo_token"] = self._cipher_for().decrypt(stored)
            return d
        decoded = _legacy_decode_token(stored)
        encrypted = self._cipher_for().encrypt(decoded)
        conn.execute(
            "UPDATE registrations SET repo_token = ? WHERE user_id = ?",
            (encrypted, d["user_id"]),
        )
        conn.commit()
        d["repo_token"] = decoded
        return d


# ─── Singleton ───
_token_store: Optional[TokenStore] = None


def get_token_store():
    global _token_store
    if _token_store is None:
        cfg = get_config()
        if cfg.database.type == "postgres":
            from database.pg_token_store import PgTokenStore
            _token_store = PgTokenStore()
        else:
            _token_store = TokenStore()
    return _token_store
