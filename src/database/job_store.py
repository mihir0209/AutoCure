"""Durable SQLite/PostgreSQL job outbox store (H6).

Only publication jobs use this store initially, but the schema and lease
operations are generic so later phases can reuse the durable worker contract.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

import psycopg2
import psycopg2.extras

from config import get_config
from request_limits import truncate_text
from utils.logger import setup_colored_logger

logger = setup_colored_logger("job_store")

_STATUSES = ("pending", "running", "succeeded", "failed", "cancelled")
_RESULT_MAX_BYTES = 16384
_ERROR_MAX_BYTES = 1024
_STALE_ERROR = "Publication job expired"
_NON_PUBLICATION_STALE_ERROR = "Job expired"
_EXHAUSTED_ERROR = "Lease expired; retries exhausted"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _encode_bounded(value: Any) -> str:
    encoded = _canonical_json(value if isinstance(value, dict) else {})
    if len(encoded.encode("utf-8")) > _RESULT_MAX_BYTES:
        return '{"truncated":true}'
    return encoded


def _bounded_error(error: Any) -> str:
    text = str(error) if error is not None else ""
    return truncate_text(text, _ERROR_MAX_BYTES)


def _payload_json(payload: Any, *, max_bytes: int) -> str:
    if not isinstance(payload, dict):
        raise ValueError("Job payload must be an object")
    try:
        encoded = _canonical_json(payload)
        raw = encoded.encode("utf-8")
    except (TypeError, ValueError):
        raise ValueError("Job payload must be JSON serializable") from None
    if len(raw) > max_bytes:
        raise ValueError("Job payload exceeds limits")
    return encoded


def _parse_json(text: str) -> Dict[str, Any]:
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


@dataclass
class JobRecord:
    job_id: str
    kind: str
    subject_id: str
    scope_key: str
    idempotency_key: Optional[str]
    payload_json: str
    progress_json: str
    status: str
    attempts: int
    max_attempts: int
    available_at: float
    lease_owner: str
    lease_expires_at: Optional[float]
    last_error: str
    result_json: str
    created_at: float
    updated_at: float
    finished_at: Optional[float]

    @property
    def payload(self) -> Dict[str, Any]:
        return _parse_json(self.payload_json)

    @property
    def progress(self) -> Dict[str, Any]:
        return _parse_json(self.progress_json)

    @property
    def result(self) -> Dict[str, Any]:
        return _parse_json(self.result_json)


def _validate_enqueue(kind, payload, subject_id, scope_key, idempotency_key, max_attempts):
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("Job kind must not be empty")
    if not isinstance(subject_id, str) or not isinstance(scope_key, str):
        raise ValueError("Job keys must be strings")
    if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key):
        raise ValueError("Invalid idempotency key")
    if (not isinstance(max_attempts, int) or isinstance(max_attempts, bool)
            or not 1 <= max_attempts <= 10):
        raise ValueError("max_attempts must be between 1 and 10")
    max_bytes = int(get_config().max_request_bytes)
    encoded = _payload_json(payload, max_bytes=max_bytes)
    return kind.strip(), encoded


def _validate_progress(progress: Any) -> str:
    if not isinstance(progress, dict):
        raise ValueError("Progress must be an object")
    return _encode_bounded(progress)


class JobStore:
    """SQLite-backed durable job store."""

    def __init__(self, db_path: Optional[Path] = None, *, now: Callable[[], float] = time.time):
        cfg = get_config()
        self.db_path = Path(db_path) if db_path is not None else (
            Path(cfg.logs_path).parent / "data" / "jobs.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._now = now
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _write_tx(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _init_db(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    subject_id TEXT NOT NULL DEFAULT '',
                    scope_key TEXT NOT NULL DEFAULT '',
                    idempotency_key TEXT UNIQUE,
                    payload_json TEXT NOT NULL,
                    progress_json TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    available_at REAL NOT NULL,
                    lease_owner TEXT NOT NULL DEFAULT '',
                    lease_expires_at REAL,
                    last_error TEXT NOT NULL DEFAULT '',
                    result_json TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    finished_at REAL
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, available_at)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_subject ON jobs(kind, subject_id, status)")
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @staticmethod
    def _record(row) -> Optional[JobRecord]:
        if row is None:
            return None
        return JobRecord(
            job_id=row["job_id"], kind=row["kind"], subject_id=row["subject_id"],
            scope_key=row["scope_key"], idempotency_key=row["idempotency_key"],
            payload_json=row["payload_json"], progress_json=row["progress_json"],
            status=row["status"], attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]), available_at=float(row["available_at"]),
            lease_owner=row["lease_owner"],
            lease_expires_at=(None if row["lease_expires_at"] is None
                              else float(row["lease_expires_at"])),
            last_error=row["last_error"], result_json=row["result_json"],
            created_at=float(row["created_at"]), updated_at=float(row["updated_at"]),
            finished_at=(None if row["finished_at"] is None else float(row["finished_at"])),
        )

    def _existing_idempotent(self, key):
        if key is None:
            return None
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM jobs WHERE idempotency_key = ?", (key,)).fetchone()
            return self._record(row)
        finally:
            conn.close()

    def _insert(self, conn, *, job_id, kind, payload, subject_id, scope_key,
                idempotency_key, max_attempts, now, status="pending", attempts=0,
                lease_owner="", lease_expires_at=None):
        conn.execute(
            """INSERT INTO jobs (
                job_id, kind, subject_id, scope_key, idempotency_key, payload_json,
                progress_json, status, attempts, max_attempts, available_at,
                lease_owner, lease_expires_at, last_error, result_json,
                created_at, updated_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, '', '', ?, ?, NULL)""",
            (job_id, kind, subject_id, scope_key, idempotency_key, payload,
             status, attempts, max_attempts, now, lease_owner, lease_expires_at,
             now, now),
        )

    def enqueue(self, kind, payload, *, subject_id="", scope_key="",
                idempotency_key=None, available_at=None, max_attempts=3) -> JobRecord:
        kind, encoded = _validate_enqueue(kind, payload, subject_id, scope_key,
                                          idempotency_key, max_attempts)
        now = float(self._now())
        available = now if available_at is None else float(available_at)
        job_id = uuid.uuid4().hex
        try:
            with self._write_tx() as conn:
                self._insert(conn, job_id=job_id, kind=kind, payload=encoded,
                             subject_id=subject_id, scope_key=scope_key,
                             idempotency_key=idempotency_key, max_attempts=max_attempts,
                             now=now,
                             lease_expires_at=None)
                conn.execute("UPDATE jobs SET available_at = ? WHERE job_id = ?",
                             (available, job_id))
        except sqlite3.IntegrityError:
            existing = self._existing_idempotent(idempotency_key)
            if existing is not None:
                return existing
            raise
        return self.get(job_id)

    def enqueue_claimed(self, kind, payload, *, subject_id="", scope_key="",
                        idempotency_key=None, max_attempts=3, owner,
                        lease_seconds) -> JobRecord:
        kind, encoded = _validate_enqueue(kind, payload, subject_id, scope_key,
                                          idempotency_key, max_attempts)
        now = float(self._now())
        job_id = uuid.uuid4().hex
        try:
            with self._write_tx() as conn:
                self._insert(conn, job_id=job_id, kind=kind, payload=encoded,
                             subject_id=subject_id, scope_key=scope_key,
                             idempotency_key=idempotency_key, max_attempts=max_attempts,
                             now=now)
                conn.execute(
                    """UPDATE jobs SET status = 'running', attempts = 1,
                       lease_owner = ?, lease_expires_at = ?, updated_at = ?
                       WHERE job_id = ? AND status = 'pending'""",
                    (owner, now + float(lease_seconds), now, job_id),
                )
        except sqlite3.IntegrityError:
            existing = self._existing_idempotent(idempotency_key)
            if existing is not None:
                return existing
            raise
        return self.get(job_id)

    def get(self, job_id) -> Optional[JobRecord]:
        conn = self._conn()
        try:
            return self._record(conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())
        finally:
            conn.close()

    def active_publication(self, report_id, *, now=None, max_age_seconds=86400):
        if not isinstance(report_id, str) or not report_id:
            return None
        now = float(self._now() if now is None else now)
        conn = self._conn()
        try:
            row = conn.execute(
                """SELECT * FROM jobs
                   WHERE kind = 'publish_review' AND subject_id = ?
                     AND status IN ('pending', 'running') AND updated_at > ?
                   ORDER BY created_at ASC, job_id ASC LIMIT 1""",
                (report_id, now - float(max_age_seconds)),
            ).fetchone()
            return self._record(row)
        finally:
            conn.close()

    def expire_orphans(self, *, now=None, max_age_seconds=86400) -> int:
        now = float(self._now() if now is None else now)
        stale_before = now - float(max_age_seconds)
        with self._write_tx() as conn:
            cur = conn.execute(
                """UPDATE jobs
                   SET status = 'failed',
                       last_error = CASE WHEN kind = 'publish_review' THEN ? ELSE ? END,
                       lease_owner = '', lease_expires_at = NULL,
                       finished_at = ?, updated_at = ?
                   WHERE status IN ('pending', 'running') AND updated_at <= ?""",
                (_STALE_ERROR, _NON_PUBLICATION_STALE_ERROR, now, now, stale_before),
            )
            count = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            cur = conn.execute(
                """UPDATE jobs
                   SET status = 'failed', last_error = ?, lease_owner = '',
                       lease_expires_at = NULL, finished_at = ?, updated_at = ?
                   WHERE status = 'running' AND lease_expires_at IS NOT NULL
                     AND lease_expires_at <= ? AND attempts >= max_attempts""",
                (_EXHAUSTED_ERROR, now, now, now),
            )
            count += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        return count

    def _expired_exhausted_cleanup(self, now):
        with self._write_tx() as conn:
            conn.execute(
                """UPDATE jobs
                   SET status = 'failed', last_error = ?, lease_owner = '',
                       lease_expires_at = NULL, finished_at = ?, updated_at = ?
                   WHERE status = 'running' AND lease_expires_at IS NOT NULL
                     AND lease_expires_at <= ? AND attempts >= max_attempts""",
                (_EXHAUSTED_ERROR, now, now, now),
            )

    def claim_next(self, owner, lease_seconds, *, kinds=None,
                   scope_keys=None) -> Optional[JobRecord]:
        if not owner:
            raise ValueError("owner is required")
        now = float(self._now())
        self._expired_exhausted_cleanup(now)
        clauses = [
            "((status = 'pending' AND available_at <= ? AND attempts < max_attempts)"
            " OR (status = 'running' AND lease_expires_at IS NOT NULL"
            " AND lease_expires_at <= ? AND attempts < max_attempts))",
        ]
        params: List[Any] = [now, now]
        if kinds is not None:
            kinds = list(kinds)
            if not kinds:
                return None
            clauses.append("kind IN (" + ",".join("?" for _ in kinds) + ")")
            params.extend(kinds)
        if scope_keys is not None:
            keys = [k for k in scope_keys if isinstance(k, str) and k]
            if keys:
                clauses.append("((kind != 'publish_review' AND scope_key = '')"
                               " OR (scope_key != '' AND scope_key IN ("
                               + ",".join("?" for _ in keys) + ")))")
                params.extend(keys)
            else:
                clauses.append("kind != 'publish_review' AND scope_key = ''")
        where = " AND ".join(clauses)
        with self._write_tx() as conn:
            row = conn.execute(
                f"SELECT job_id FROM jobs WHERE {where} "
                "ORDER BY available_at ASC, created_at ASC, job_id ASC LIMIT 1",
                params,
            ).fetchone()
            if row is None:
                return None
            job_id = row["job_id"]
            cur = conn.execute(
                """UPDATE jobs
                   SET status = 'running', lease_owner = ?, lease_expires_at = ?,
                       attempts = attempts + 1, updated_at = ?
                   WHERE job_id = ? AND attempts < max_attempts
                     AND (status = 'pending' OR status = 'running')""",
                (owner, now + float(lease_seconds), now, job_id),
            )
            if cur.rowcount != 1:
                return None
            result = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._record(result)

    def claim_job(self, job_id, owner, lease_seconds) -> Optional[JobRecord]:
        if not owner:
            raise ValueError("owner is required")
        now = float(self._now())
        with self._write_tx() as conn:
            row = conn.execute(
                """SELECT job_id FROM jobs
                   WHERE job_id = ? AND status = 'pending' AND available_at <= ?
                     AND attempts < max_attempts""",
                (job_id, now),
            ).fetchone()
            if row is None:
                return None
            cur = conn.execute(
                """UPDATE jobs SET status = 'running', lease_owner = ?,
                   lease_expires_at = ?, attempts = attempts + 1, updated_at = ?
                   WHERE job_id = ? AND status = 'pending'""",
                (owner, now + float(lease_seconds), now, job_id),
            )
            if cur.rowcount != 1:
                return None
            return self._record(conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone())

    def renew_lease(self, job_id, owner, lease_seconds) -> bool:
        now = float(self._now())
        conn = self._conn()
        try:
            cur = conn.execute(
                """UPDATE jobs SET lease_expires_at = ?, updated_at = ?
                   WHERE job_id = ? AND status = 'running' AND lease_owner = ?""",
                (now + float(lease_seconds), now, job_id, owner),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def owns_lease(self, job_id, owner) -> bool:
        conn = self._conn()
        try:
            row = conn.execute(
                """SELECT 1 FROM jobs
                   WHERE job_id = ? AND status = 'running' AND lease_owner = ?""",
                (job_id, owner),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def set_progress(self, job_id, owner, progress: dict) -> bool:
        encoded = _validate_progress(progress)
        now = float(self._now())
        conn = self._conn()
        try:
            cur = conn.execute(
                """UPDATE jobs SET progress_json = ?, updated_at = ?
                   WHERE job_id = ? AND status = 'running' AND lease_owner = ?""",
                (encoded, now, job_id, owner),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def complete(self, job_id, owner, *, result=None) -> bool:
        encoded = _encode_bounded(result)
        now = float(self._now())
        conn = self._conn()
        try:
            cur = conn.execute(
                """UPDATE jobs
                   SET status = 'succeeded', result_json = ?, last_error = '',
                       lease_owner = '', lease_expires_at = NULL,
                       finished_at = ?, updated_at = ?
                   WHERE job_id = ? AND status = 'running' AND lease_owner = ?""",
                (encoded, now, now, job_id, owner),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def fail(self, job_id, owner, error, *, retryable=True,
             retry_delays=(5, 30, 120), result=None) -> str:
        now = float(self._now())
        with self._write_tx() as conn:
            row = conn.execute(
                """SELECT attempts, max_attempts, result_json FROM jobs
                   WHERE job_id = ? AND status = 'running' AND lease_owner = ?""",
                (job_id, owner),
            ).fetchone()
            if row is None:
                return ""
            attempts = int(row["attempts"])
            max_attempts = int(row["max_attempts"])
            retry = bool(retryable) and attempts < max_attempts
            error_text = _bounded_error(error)
            delays = list(retry_delays or [])
            if retry:
                delay = delays[min(attempts - 1, len(delays) - 1)] if delays else 0
                next_at = now + max(0.0, float(delay))
                result_json = row["result_json"]
                if result is not None:
                    result_json = _encode_bounded(result)
                conn.execute(
                    """UPDATE jobs
                       SET status = 'pending', available_at = ?, last_error = ?,
                           result_json = ?, lease_owner = '', lease_expires_at = NULL,
                           updated_at = ?
                       WHERE job_id = ?""",
                    (next_at, error_text, result_json, now, job_id),
                )
                return "pending"
            result_json = _encode_bounded(result) if result is not None else "{}"
            conn.execute(
                """UPDATE jobs
                   SET status = 'failed', last_error = ?, result_json = ?,
                       lease_owner = '', lease_expires_at = NULL,
                       finished_at = ?, updated_at = ?
                   WHERE job_id = ?""",
                (error_text, result_json, now, now, job_id),
            )
            return "failed"

    def defer(self, job_id, owner, delay) -> bool:
        now = float(self._now())
        available = now + max(0.0, float(delay or 0))
        conn = self._conn()
        try:
            cur = conn.execute(
                """UPDATE jobs
                   SET status = 'pending', available_at = ?, lease_owner = '',
                       lease_expires_at = NULL, updated_at = ?,
                       attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END
                   WHERE job_id = ? AND status = 'running' AND lease_owner = ?""",
                (available, now, job_id, owner),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def cancel(self, job_id, owner=None) -> bool:
        now = float(self._now())
        conn = self._conn()
        try:
            if owner is None:
                cur = conn.execute(
                    """UPDATE jobs
                       SET status = 'cancelled', last_error = '', lease_owner = '',
                           lease_expires_at = NULL, finished_at = ?, updated_at = ?
                       WHERE job_id = ? AND status IN ('pending', 'running')""",
                    (now, now, job_id),
                )
            else:
                cur = conn.execute(
                    """UPDATE jobs
                       SET status = 'cancelled', last_error = '', lease_owner = '',
                           lease_expires_at = NULL, finished_at = ?, updated_at = ?
                       WHERE job_id = ? AND status IN ('pending', 'running')
                         AND lease_owner = ?""",
                    (now, now, job_id, owner),
                )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def list_jobs(self, *, status=None, kind=None, limit=100) -> List[JobRecord]:
        limit = int(limit)
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        clauses = []
        params: List[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        conn = self._conn()
        try:
            rows = conn.execute(
                f"SELECT * FROM jobs{where} ORDER BY created_at ASC, job_id ASC LIMIT ?",
                params,
            ).fetchall()
            return [self._record(row) for row in rows]
        finally:
            conn.close()


class PgJobStore:
    """PostgreSQL-backed durable job store."""

    def __init__(self, *, now: Callable[[], float] = time.time):
        cfg = get_config().database
        self._connection = dict(host=cfg.host, port=cfg.port, dbname=cfg.database,
                                user=cfg.user, password=cfg.password)
        self._now = now
        self._initialize_storage()

    def _initialize_storage(self):
        conn = psycopg2.connect(**self._connection)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_lock(hashtext('autocure_job_schema'))")
                try:
                    self._ensure_schema()
                finally:
                    cur.execute("SELECT pg_advisory_unlock(hashtext('autocure_job_schema'))")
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
        except BaseException:
            try:
                c.rollback()
            except Exception:
                pass
            raise
        finally:
            c.close()

    def _ensure_schema(self):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS jobs (
                        job_id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        subject_id TEXT NOT NULL DEFAULT '',
                        scope_key TEXT NOT NULL DEFAULT '',
                        idempotency_key TEXT UNIQUE,
                        payload_json TEXT NOT NULL,
                        progress_json TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        max_attempts INTEGER NOT NULL DEFAULT 3,
                        available_at DOUBLE PRECISION NOT NULL,
                        lease_owner TEXT NOT NULL DEFAULT '',
                        lease_expires_at DOUBLE PRECISION,
                        last_error TEXT NOT NULL DEFAULT '',
                        result_json TEXT NOT NULL DEFAULT '',
                        created_at DOUBLE PRECISION NOT NULL,
                        updated_at DOUBLE PRECISION NOT NULL,
                        finished_at DOUBLE PRECISION
                    )
                """)
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, available_at)"
                )
                cur.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_subject ON jobs(kind, subject_id, status)"
                )
        logger.info("PG job schema ready")

    @staticmethod
    def _record(row) -> Optional[JobRecord]:
        if row is None:
            return None
        return JobRecord(**{key: row[key] for key in (
            "job_id", "kind", "subject_id", "scope_key", "idempotency_key",
            "payload_json", "progress_json", "status", "attempts", "max_attempts",
            "available_at", "lease_owner", "lease_expires_at", "last_error",
            "result_json", "created_at", "updated_at", "finished_at")})

    def _existing_idempotent(self, key):
        if key is None:
            return None
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM jobs WHERE idempotency_key = %s", (key,))
                return self._record(cur.fetchone())

    def enqueue(self, kind, payload, *, subject_id="", scope_key="",
                idempotency_key=None, available_at=None, max_attempts=3) -> JobRecord:
        kind, encoded = _validate_enqueue(kind, payload, subject_id, scope_key,
                                          idempotency_key, max_attempts)
        now = float(self._now())
        available = now if available_at is None else float(available_at)
        job_id = uuid.uuid4().hex
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                if idempotency_key is not None:
                    cur.execute(
                        """INSERT INTO jobs (
                            job_id, kind, subject_id, scope_key, idempotency_key,
                            payload_json, progress_json, status, attempts,
                            max_attempts, available_at, lease_owner,
                            lease_expires_at, last_error, result_json,
                            created_at, updated_at, finished_at
                        ) VALUES (%s,%s,%s,%s,%s,%s,'','pending',0,%s,%s,'',NULL,'','',%s,%s,NULL)
                        ON CONFLICT (idempotency_key) DO NOTHING RETURNING job_id""",
                        (job_id, kind, subject_id, scope_key, idempotency_key,
                         encoded, max_attempts, available, now, now),
                    )
                    row = cur.fetchone()
                    if row is None:
                        cur.execute("SELECT * FROM jobs WHERE idempotency_key = %s",
                                    (idempotency_key,))
                        return self._record(cur.fetchone())
                else:
                    cur.execute(
                        """INSERT INTO jobs (
                            job_id, kind, subject_id, scope_key, idempotency_key,
                            payload_json, progress_json, status, attempts,
                            max_attempts, available_at, lease_owner,
                            lease_expires_at, last_error, result_json,
                            created_at, updated_at, finished_at
                        ) VALUES (%s,%s,%s,%s,NULL,%s,'','pending',0,%s,%s,'',NULL,'','',%s,%s,NULL)""",
                        (job_id, kind, subject_id, scope_key, encoded, max_attempts,
                         available, now, now),
                    )
        return self.get(job_id)

    def enqueue_claimed(self, kind, payload, *, subject_id="", scope_key="",
                        idempotency_key=None, max_attempts=3, owner,
                        lease_seconds) -> JobRecord:
        kind, encoded = _validate_enqueue(kind, payload, subject_id, scope_key,
                                          idempotency_key, max_attempts)
        now = float(self._now())
        job_id = uuid.uuid4().hex
        inserted = False
        with self._tx_conn() as conn:
            with conn.cursor() as cur:
                if idempotency_key is not None:
                    cur.execute(
                        """INSERT INTO jobs (
                            job_id, kind, subject_id, scope_key, idempotency_key,
                            payload_json, progress_json, status, attempts,
                            max_attempts, available_at, lease_owner,
                            lease_expires_at, last_error, result_json,
                            created_at, updated_at, finished_at
                        ) VALUES (%s,%s,%s,%s,%s,%s,'','pending',0,%s,%s,'',NULL,'','',%s,%s,NULL)
                        ON CONFLICT (idempotency_key) DO NOTHING RETURNING job_id""",
                        (job_id, kind, subject_id, scope_key, idempotency_key,
                         encoded, max_attempts, now, now, now),
                    )
                    inserted = cur.fetchone() is not None
                else:
                    cur.execute(
                        """INSERT INTO jobs (
                            job_id, kind, subject_id, scope_key, idempotency_key,
                            payload_json, progress_json, status, attempts,
                            max_attempts, available_at, lease_owner,
                            lease_expires_at, last_error, result_json,
                            created_at, updated_at, finished_at
                        ) VALUES (%s,%s,%s,%s,NULL,%s,'','pending',0,%s,%s,'',NULL,'','',%s,%s,NULL)""",
                        (job_id, kind, subject_id, scope_key, encoded, max_attempts,
                         now, now, now),
                    )
                    inserted = True
                if inserted:
                    cur.execute(
                        """UPDATE jobs SET status='running', attempts=1,
                           lease_owner=%s, lease_expires_at=%s, updated_at=%s
                           WHERE job_id=%s AND status='pending'""",
                        (owner, now + float(lease_seconds), now, job_id),
                    )
            if not inserted:
                conn.rollback()
                existing = self._existing_idempotent(idempotency_key)
                if existing is not None:
                    return existing
                raise RuntimeError("Idempotency job lookup failed")
        return self.get(job_id)

    def get(self, job_id) -> Optional[JobRecord]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM jobs WHERE job_id = %s", (job_id,))
                return self._record(cur.fetchone())

    def active_publication(self, report_id, *, now=None, max_age_seconds=86400):
        if not isinstance(report_id, str) or not report_id:
            return None
        now = float(self._now() if now is None else now)
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """SELECT * FROM jobs
                       WHERE kind = 'publish_review' AND subject_id = %s
                         AND status IN ('pending', 'running') AND updated_at > %s
                       ORDER BY created_at ASC, job_id ASC LIMIT 1""",
                    (report_id, now - float(max_age_seconds)),
                )
                return self._record(cur.fetchone())

    def expire_orphans(self, *, now=None, max_age_seconds=86400) -> int:
        now = float(self._now() if now is None else now)
        stale_before = now - float(max_age_seconds)
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE jobs
                       SET status='failed',
                           last_error=CASE WHEN kind='publish_review' THEN %s ELSE %s END,
                           lease_owner='', lease_expires_at=NULL,
                           finished_at=%s, updated_at=%s
                       WHERE status IN ('pending','running') AND updated_at <= %s""",
                    (_STALE_ERROR, _NON_PUBLICATION_STALE_ERROR, now, now, stale_before),
                )
                count = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                cur.execute(
                    """UPDATE jobs
                       SET status='failed', last_error=%s, lease_owner='',
                           lease_expires_at=NULL, finished_at=%s, updated_at=%s
                       WHERE status='running' AND lease_expires_at IS NOT NULL
                         AND lease_expires_at <= %s AND attempts >= max_attempts""",
                    (_EXHAUSTED_ERROR, now, now, now),
                )
                count += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        return count

    def _expired_exhausted_cleanup(self, now):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE jobs
                       SET status='failed', last_error=%s, lease_owner='',
                           lease_expires_at=NULL, finished_at=%s, updated_at=%s
                       WHERE status='running' AND lease_expires_at IS NOT NULL
                         AND lease_expires_at <= %s AND attempts >= max_attempts""",
                    (_EXHAUSTED_ERROR, now, now, now),
                )

    def claim_next(self, owner, lease_seconds, *, kinds=None,
                   scope_keys=None) -> Optional[JobRecord]:
        if not owner:
            raise ValueError("owner is required")
        now = float(self._now())
        self._expired_exhausted_cleanup(now)
        clauses = [
            "((status = 'pending' AND available_at <= %s AND attempts < max_attempts)"
            " OR (status = 'running' AND lease_expires_at IS NOT NULL"
            " AND lease_expires_at <= %s AND attempts < max_attempts))",
        ]
        params: List[Any] = [now, now]
        if kinds is not None:
            kinds = list(kinds)
            if not kinds:
                return None
            clauses.append("kind IN (" + ",".join("%s" for _ in kinds) + ")")
            params.extend(kinds)
        if scope_keys is not None:
            keys = [k for k in scope_keys if isinstance(k, str) and k]
            if keys:
                clauses.append("((kind != 'publish_review' AND scope_key = '')"
                               " OR (scope_key != '' AND scope_key IN ("
                               + ",".join("%s" for _ in keys) + ")))")
                params.extend(keys)
            else:
                clauses.append("kind != 'publish_review' AND scope_key = ''")
        where = " AND ".join(clauses)
        sql = f"""
            UPDATE jobs
            SET status='running', lease_owner=%s, lease_expires_at=%s,
                attempts=attempts+1, updated_at=%s
            WHERE job_id = (
                SELECT job_id FROM jobs WHERE {where}
                ORDER BY available_at ASC, created_at ASC, job_id ASC
                FOR UPDATE SKIP LOCKED LIMIT 1
            ) AND attempts < max_attempts AND status IN ('pending','running')
            RETURNING *
        """
        with self._tx_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, [owner, now + float(lease_seconds), now] + params)
                return self._record(cur.fetchone())

    def claim_job(self, job_id, owner, lease_seconds) -> Optional[JobRecord]:
        if not owner:
            raise ValueError("owner is required")
        now = float(self._now())
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """UPDATE jobs
                       SET status='running', lease_owner=%s, lease_expires_at=%s,
                           attempts=attempts+1, updated_at=%s
                       WHERE job_id=%s AND status='pending' AND available_at <= %s
                         AND attempts < max_attempts
                       RETURNING *""",
                    (owner, now + float(lease_seconds), now, job_id, now),
                )
                return self._record(cur.fetchone())

    def renew_lease(self, job_id, owner, lease_seconds) -> bool:
        now = float(self._now())
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE jobs SET lease_expires_at=%s, updated_at=%s
                       WHERE job_id=%s AND status='running' AND lease_owner=%s""",
                    (now + float(lease_seconds), now, job_id, owner),
                )
                return cur.rowcount == 1

    def owns_lease(self, job_id, owner) -> bool:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT 1 FROM jobs
                       WHERE job_id=%s AND status='running' AND lease_owner=%s""",
                    (job_id, owner),
                )
                return cur.fetchone() is not None

    def set_progress(self, job_id, owner, progress: dict) -> bool:
        encoded = _validate_progress(progress)
        now = float(self._now())
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE jobs SET progress_json=%s, updated_at=%s
                       WHERE job_id=%s AND status='running' AND lease_owner=%s""",
                    (encoded, now, job_id, owner),
                )
                return cur.rowcount == 1

    def complete(self, job_id, owner, *, result=None) -> bool:
        encoded = _encode_bounded(result)
        now = float(self._now())
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE jobs
                       SET status='succeeded', result_json=%s, last_error='',
                           lease_owner='', lease_expires_at=NULL,
                           finished_at=%s, updated_at=%s
                       WHERE job_id=%s AND status='running' AND lease_owner=%s""",
                    (encoded, now, now, job_id, owner),
                )
                return cur.rowcount == 1

    def fail(self, job_id, owner, error, *, retryable=True,
             retry_delays=(5, 30, 120), result=None) -> str:
        now = float(self._now())
        with self._tx_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """SELECT attempts, max_attempts, result_json FROM jobs
                       WHERE job_id=%s AND status='running' AND lease_owner=%s
                       FOR UPDATE""",
                    (job_id, owner),
                )
                row = cur.fetchone()
                if row is None:
                    return ""
                attempts = int(row["attempts"])
                max_attempts = int(row["max_attempts"])
                retry = bool(retryable) and attempts < max_attempts
                error_text = _bounded_error(error)
                delays = list(retry_delays or [])
                if retry:
                    delay = delays[min(attempts - 1, len(delays) - 1)] if delays else 0
                    next_at = now + max(0.0, float(delay))
                    result_json = row["result_json"]
                    if result is not None:
                        result_json = _encode_bounded(result)
                    cur.execute(
                        """UPDATE jobs
                           SET status='pending', available_at=%s, last_error=%s,
                               result_json=%s, lease_owner='', lease_expires_at=NULL,
                               updated_at=%s WHERE job_id=%s""",
                        (next_at, error_text, result_json, now, job_id),
                    )
                    return "pending"
                result_json = _encode_bounded(result) if result is not None else "{}"
                cur.execute(
                    """UPDATE jobs
                       SET status='failed', last_error=%s, result_json=%s,
                           lease_owner='', lease_expires_at=NULL,
                           finished_at=%s, updated_at=%s WHERE job_id=%s""",
                    (error_text, result_json, now, now, job_id),
                )
                return "failed"

    def defer(self, job_id, owner, delay) -> bool:
        now = float(self._now())
        available = now + max(0.0, float(delay or 0))
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE jobs
                       SET status='pending', available_at=%s, lease_owner='',
                           lease_expires_at=NULL, updated_at=%s,
                           attempts=CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END
                       WHERE job_id=%s AND status='running' AND lease_owner=%s""",
                    (available, now, job_id, owner),
                )
                return cur.rowcount == 1

    def cancel(self, job_id, owner=None) -> bool:
        now = float(self._now())
        with self._conn() as conn:
            with conn.cursor() as cur:
                if owner is None:
                    cur.execute(
                        """UPDATE jobs
                           SET status='cancelled', last_error='', lease_owner='',
                               lease_expires_at=NULL, finished_at=%s, updated_at=%s
                           WHERE job_id=%s AND status IN ('pending','running')""",
                        (now, now, job_id),
                    )
                else:
                    cur.execute(
                        """UPDATE jobs
                           SET status='cancelled', last_error='', lease_owner='',
                               lease_expires_at=NULL, finished_at=%s, updated_at=%s
                           WHERE job_id=%s AND status IN ('pending','running')
                             AND lease_owner=%s""",
                        (now, now, job_id, owner),
                    )
                return cur.rowcount == 1

    def list_jobs(self, *, status=None, kind=None, limit=100) -> List[JobRecord]:
        limit = int(limit)
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        clauses = []
        params: List[Any] = []
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        if kind is not None:
            clauses.append("kind = %s")
            params.append(kind)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    f"SELECT * FROM jobs{where} ORDER BY created_at ASC, job_id ASC LIMIT %s",
                    params,
                )
                return [self._record(row) for row in cur.fetchall()]


_store = None


def get_job_store():
    global _store
    if _store is None:
        cfg = get_config()
        if getattr(cfg.database, "type", "sqlite") == "postgres":
            _store = PgJobStore()
        else:
            _store = JobStore()
    return _store


def reset_job_store_for_tests():
    global _store
    _store = None
