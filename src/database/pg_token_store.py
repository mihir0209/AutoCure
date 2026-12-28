"""
PostgreSQL-backed TokenStore — same interface as token_store.TokenStore.
Repository/access tokens are encrypted at rest with the H3 cipher; legacy
Base64 rows are migrated on read.
"""

import base64
from contextlib import closing
from pathlib import Path
from typing import Optional, Dict, Any

import psycopg2
import psycopg2.extras

from config import get_config
from token_crypto import TokenCipher, TokenCryptoError, resolve_cipher
from utils.logger import setup_colored_logger

logger = setup_colored_logger("pg_token_store")


def _legacy_decode_token(encoded: str) -> str:
    if not encoded:
        return ""
    try:
        return base64.b64decode(encoded.encode("ascii")).decode("utf-8")
    except Exception:
        return encoded


class PgTokenStore:
    """PostgreSQL-backed store for user registrations and encrypted PAT tokens."""

    def __init__(self, *, profile: Optional[str] = None, cipher: Optional[TokenCipher] = None):
        resolved = profile if profile is not None else getattr(get_config(), "profile", "trusted-local")
        if not isinstance(resolved, str) or resolved.strip() not in ("production", "trusted-local"):
            raise ValueError("Invalid token profile")
        self.profile = resolved.strip()
        self._cipher = cipher
        cfg = get_config().database
        self._connection = dict(host=cfg.host, port=cfg.port, dbname=cfg.database,
                                user=cfg.user, password=cfg.password)
        self._ensure_schema()

    def _conn(self):
        c = psycopg2.connect(**self._connection)
        c.autocommit = True
        return closing(c)

    def _ensure_schema(self):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS token_registrations (
                        user_id TEXT PRIMARY KEY,
                        email TEXT DEFAULT '',
                        repo_url TEXT DEFAULT '',
                        repo_token TEXT DEFAULT '',
                        base_branch TEXT DEFAULT 'main',
                        notification_email TEXT DEFAULT NULL,
                        owner TEXT DEFAULT '',
                        created_at TEXT DEFAULT now()::text
                    )
                """)
                cur.execute("ALTER TABLE token_registrations ADD COLUMN IF NOT EXISTS owner TEXT DEFAULT ''")
        logger.info("PG token store ready")

    def _cipher_for(self) -> TokenCipher:
        if self._cipher is None:
            cfg = get_config()
            key_path = Path(getattr(cfg, "logs_path", "logs")).parent / "data" / "token.key"
            self._cipher = resolve_cipher(
                self.profile, getattr(cfg, "token_key", ""),
                getattr(cfg, "token_key_previous", ""), key_path,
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
        encoded_token = self._encode_for_save(repo_token)
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO token_registrations
                        (user_id, email, repo_url, repo_token, base_branch, notification_email, owner, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, COALESCE(%s, now()::text))
                    ON CONFLICT (user_id) DO UPDATE SET
                        email = EXCLUDED.email,
                        repo_url = EXCLUDED.repo_url,
                        repo_token = EXCLUDED.repo_token,
                        base_branch = EXCLUDED.base_branch,
                        notification_email = EXCLUDED.notification_email,
                        owner = EXCLUDED.owner
                """, (user_id, email, repo_url, encoded_token, base_branch, notification_email, owner, created_at))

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
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO token_registrations
                        (user_id, email, repo_url, repo_token, base_branch, notification_email, owner, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, COALESCE(%s, now()::text))
                    ON CONFLICT (user_id) DO NOTHING
                    RETURNING user_id
                """, (user_id, email, repo_url, encoded_token, base_branch,
                      notification_email, owner, created_at))
                return cur.fetchone() is not None

    def get_registration(self, user_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM token_registrations WHERE user_id = %s", (user_id,))
                row = cur.fetchone()
                if not row:
                    return None
                return self._row_to_dict(row, cur)

    def get_all_registrations(self) -> Dict[str, Dict[str, Any]]:
        result = {}
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM token_registrations")
                for row in cur.fetchall():
                    d = self._row_to_dict(row, cur)
                    result[d["user_id"]] = d
        return result

    def get_registrations_by_owner(self, owner: str) -> Dict[str, Dict[str, Any]]:
        result = {}
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM token_registrations WHERE owner = %s", (owner,))
                for row in cur.fetchall():
                    d = self._row_to_dict(row, cur)
                    result[d["user_id"]] = d
        return result

    def delete_registration(self, user_id: str):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM token_registrations WHERE user_id = %s", (user_id,))
                return cur.rowcount == 1

    def count(self) -> int:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM token_registrations")
                return cur.fetchone()[0]

    def _row_to_dict(self, row, cursor) -> Dict[str, Any]:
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
        cursor.execute(
            "UPDATE token_registrations SET repo_token = %s WHERE user_id = %s",
            (encrypted, d["user_id"]),
        )
        d["repo_token"] = decoded
        return d
