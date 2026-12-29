"""
SQLite Report Store for the Self-Healing Software System v2.0

Lightweight report metadata storage using SQLite (no external DB needed).
Stores the mapping between report IDs, files on disk, and analysis metadata.
Reports themselves are full HTML files on the filesystem; this DB just indexes them.
"""

import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any
from dataclasses import dataclass, field, asdict

from config import get_config
from utils.logger import setup_colored_logger

logger = setup_colored_logger("report_store")

# ─── Database path ───
_cfg = get_config()
DB_DIR = Path(_cfg.logs_path).parent / "data"
DB_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DB_DIR / "reports.db"

REPORTS_DIR = Path(_cfg.logs_path).parent / "reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)


_REPORT_ID_RE = re.compile(r'^[0-9a-f]{12}$')


def validate_report_id(report_id: Optional[str]) -> str:
    if report_id is None:
        return uuid.uuid4().hex[:12]
    if not isinstance(report_id, str) or not _REPORT_ID_RE.fullmatch(report_id):
        raise ValueError('Invalid report ID')
    return report_id


def _check_existing_owner(record, user_id, report_type) -> None:
    if record.user_id != user_id or record.report_type != report_type:
        raise ValueError('Report ID conflict')


def save_html_report(path: Path, html: str, *, report_id: Optional[str] = None, **metadata) -> str:
    """Only index a flushed file. Remove our new file if indexing fails."""
    if report_id is not None:
        report_id = validate_report_id(report_id)
    store = get_report_store()
    user_id = metadata.get('user_id', '')
    report_type = metadata.get('report_type', 'analysis')
    if report_id is not None:
        existing = store.get(report_id)
        if existing is not None:
            _check_existing_owner(existing, user_id, report_type)
            return existing.report_id
    report = path.open('x', encoding='utf-8')
    try:
        with report:
            report.write(html)
            report.flush()
            os.fsync(report.fileno())
        return store.insert(file_path=str(path), file_name=path.name,
                            report_id=report_id, **metadata)
    except Exception as original:
        path.unlink(missing_ok=True)
        if report_id is not None:
            try:
                existing = store.get(report_id)
            except Exception:
                raise original
            if existing is not None:
                _check_existing_owner(existing, user_id, report_type)
                return existing.report_id
        raise


# ════════════════════════════════════════════════════════════════
#  Data classes
# ════════════════════════════════════════════════════════════════

@dataclass
class ReportRecord:
    """One row in the reports table."""
    report_id: str
    user_id: str
    error_type: str
    severity: str
    confidence: float
    root_cause: str
    source_file: str
    line_number: int
    file_path: str          # absolute path on disk
    file_name: str          # just the filename
    report_type: str        # "analysis" | "review"
    proposals_count: int
    created_at: str         # ISO-8601
    proposals_json: str = ""  # JSON array of fix proposals
    branch_name: str = ""     # e.g. "autocure/fix-20260311_111933"
    branch_url: str = ""      # GitHub tree URL for the branch
    compare_url: str = ""     # GitHub compare URL (base...branch)
    fix_status: str = "pending"  # "pushed" | "failed" | "no_token" | "low_confidence" | "pending"
    publication_target: str = ""  # Fingerprint of the analyzed repository URL and base branch


# ════════════════════════════════════════════════════════════════
#  Report Store (sync — SQLite doesn't need async)
# ════════════════════════════════════════════════════════════════

class ReportStore:
    """
    SQLite-backed index for HTML reports on disk.

    Thread-safe: each method opens its own connection (or uses WAL).
    """

    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self._ensure_schema()

    # ── Schema ──

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _ensure_schema(self):
        conn = self._get_conn()
        try:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS reports (
                    report_id   TEXT PRIMARY KEY,
                    user_id     TEXT NOT NULL DEFAULT '',
                    error_type  TEXT NOT NULL DEFAULT 'Unknown',
                    severity    TEXT NOT NULL DEFAULT 'medium',
                    confidence  REAL NOT NULL DEFAULT 0.0,
                    root_cause  TEXT NOT NULL DEFAULT '',
                    source_file TEXT NOT NULL DEFAULT '',
                    line_number INTEGER NOT NULL DEFAULT 0,
                    file_path   TEXT NOT NULL,
                    file_name   TEXT NOT NULL,
                    report_type TEXT NOT NULL DEFAULT 'analysis',
                    proposals_count INTEGER NOT NULL DEFAULT 0,
                    proposals_json TEXT NOT NULL DEFAULT '',
                    created_at  TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_reports_user
                    ON reports(user_id);
                CREATE INDEX IF NOT EXISTS idx_reports_type
                    ON reports(report_type);
                CREATE INDEX IF NOT EXISTS idx_reports_created
                    ON reports(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_reports_error_type
                    ON reports(error_type);
            """)
            # Migrate existing DBs: add proposals_json if missing
            cols = [r[1] for r in conn.execute("PRAGMA table_info(reports)").fetchall()]
            if "proposals_json" not in cols:
                conn.execute("ALTER TABLE reports ADD COLUMN proposals_json TEXT NOT NULL DEFAULT ''")
            if "branch_name" not in cols:
                conn.execute("ALTER TABLE reports ADD COLUMN branch_name TEXT NOT NULL DEFAULT ''")
            if "branch_url" not in cols:
                conn.execute("ALTER TABLE reports ADD COLUMN branch_url TEXT NOT NULL DEFAULT ''")
            if "compare_url" not in cols:
                conn.execute("ALTER TABLE reports ADD COLUMN compare_url TEXT NOT NULL DEFAULT ''")
            if "fix_status" not in cols:
                conn.execute("ALTER TABLE reports ADD COLUMN fix_status TEXT NOT NULL DEFAULT 'pending'")
            if "publication_target" not in cols:
                conn.execute("ALTER TABLE reports ADD COLUMN publication_target TEXT NOT NULL DEFAULT ''")
            conn.commit()
            logger.info(f"Report store ready: {self.db_path}")
        finally:
            conn.close()

        # Normalize legacy confidence values (>1.0) to 0-1 scale
        self.normalize_existing_confidence()

    # ── CRUD ──

    def insert(
        self,
        file_path: str,
        file_name: str,
        report_type: str = "analysis",
        user_id: str = "",
        error_type: str = "Unknown",
        severity: str = "medium",
        confidence: float = 0.0,
        root_cause: str = "",
        source_file: str = "",
        line_number: int = 0,
        proposals_count: int = 0,
        proposals_json: str = "",
        publication_target: str = "",
        report_id: Optional[str] = None,
    ) -> str:
        """Insert a new report record. Returns the report_id."""
        report_id = validate_report_id(report_id)
        now = datetime.now(timezone.utc).isoformat()

        conn = self._get_conn()
        try:
            conn.execute(
                """
                INSERT INTO reports
                    (report_id, user_id, error_type, severity, confidence,
                     root_cause, source_file, line_number,
                     file_path, file_name, report_type, proposals_count,
                     proposals_json, created_at, publication_target)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (report_id, user_id, error_type, severity, self._norm_conf(confidence),
                 root_cause[:500], source_file, int(line_number or 0),
                 file_path, file_name, report_type, proposals_count,
                 proposals_json, now, publication_target),
            )
            conn.commit()
            logger.info(f"Report indexed: {report_id} ({report_type})")
            return report_id
        finally:
            conn.close()

    def get(self, report_id: str) -> Optional[ReportRecord]:
        """Fetch a single report by ID."""
        conn = self._get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM reports WHERE report_id = ?", (report_id,)
            ).fetchone()
            if not row:
                return None
            return ReportRecord(**dict(row))
        finally:
            conn.close()

    def update_branch_info(
        self,
        report_id: str,
        branch_name: str = "",
        branch_url: str = "",
        compare_url: str = "",
        fix_status: str = "pending",
    ) -> bool:
        """Update branch information after an explicit apply request."""
        conn = self._get_conn()
        try:
            cur = conn.execute(
                """UPDATE reports
                   SET branch_name = ?, branch_url = ?, compare_url = ?, fix_status = ?
                   WHERE report_id = ?""",
                (branch_name, branch_url, compare_url, fix_status, report_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def get_file_path(self, report_id: str) -> Optional[str]:
        """Get the filesystem path for a report (for serving)."""
        rec = self.get(report_id)
        if rec and Path(rec.file_path).exists():
            return rec.file_path
        return None

    def list_reports(
        self,
        user_id: Optional[str] = None,
        report_type: Optional[str] = None,
        error_type: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[ReportRecord]:
        """List reports with optional filters."""
        clauses: List[str] = []
        params: List[Any] = []

        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        if report_type:
            clauses.append("report_type = ?")
            params.append(report_type)
        if error_type:
            clauses.append("error_type LIKE ?")
            params.append(f"%{error_type}%")

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        conn = self._get_conn()
        try:
            rows = conn.execute(
                f"SELECT * FROM reports {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
            return [ReportRecord(**dict(r)) for r in rows]
        finally:
            conn.close()

    def count(
        self,
        user_id: Optional[str] = None,
        report_type: Optional[str] = None,
        error_type: Optional[str] = None,
    ) -> int:
        """Count reports with optional filters."""
        clauses: List[str] = []
        params: List[Any] = []
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        if report_type:
            clauses.append("report_type = ?")
            params.append(report_type)
        if error_type:
            clauses.append('error_type LIKE ?')
            params.append(f'%{error_type}%')
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._get_conn()
        try:
            row = conn.execute(f"SELECT COUNT(*) as cnt FROM reports {where}", params).fetchone()
            return row["cnt"] if row else 0
        finally:
            conn.close()

    def delete(self, report_id: str) -> bool:
        """Delete a report record (does NOT delete the HTML file)."""
        conn = self._get_conn()
        try:
            cur = conn.execute("DELETE FROM reports WHERE report_id = ?", (report_id,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def delete_with_file(self, report_id: str) -> bool:
        """Delete both the record and the HTML file on disk."""
        rec = self.get(report_id)
        if not rec:
            return False
        # Delete file
        p = Path(rec.file_path)
        if p.exists():
            p.unlink()
        # Delete record
        return self.delete(report_id)

    @staticmethod
    def _norm_conf(confidence: float) -> float:
        """Accept fractions, legacy ten-point scores and percentages."""
        if confidence <= 1.0:
            return max(0.0, confidence)
        if confidence <= 10.0:
            return confidence / 10.0
        if confidence <= 100.0:
            return confidence / 100.0
        return 1.0

    def normalize_existing_confidence(self) -> int:
        """Migrate legacy scores using the same rule as new inserts."""
        conn = self._get_conn()
        try:
            conn.create_function('norm_conf', 1, self._norm_conf)
            cur = conn.execute('UPDATE reports SET confidence = norm_conf(confidence) WHERE confidence NOT BETWEEN 0 AND 1')
            conn.commit()
            logger.info(f"Normalized {cur.rowcount} report confidence values")
            return cur.rowcount
        finally:
            conn.close()

    def get_latest_for_user(self, user_id: str) -> Optional[ReportRecord]:
        """Fetch the most recent report for a given user."""
        conn = self._get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM reports WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            return ReportRecord(**dict(row)) if row else None
        finally:
            conn.close()

    def count_for_user(self, user_id: str) -> int:
        """Count reports for a given user."""
        conn = self._get_conn()
        try:
            row = conn.execute(
                "SELECT COUNT(*) as c FROM reports WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            return row["c"] if row else 0
        finally:
            conn.close()

    def stats(self) -> Dict[str, Any]:
        """Quick statistics for the dashboard."""
        conn = self._get_conn()
        try:
            total = conn.execute("SELECT COUNT(*) as c FROM reports").fetchone()["c"]
            by_type = {}
            for row in conn.execute(
                "SELECT report_type, COUNT(*) as c FROM reports GROUP BY report_type"
            ).fetchall():
                by_type[row["report_type"]] = row["c"]

            by_severity = {}
            for row in conn.execute(
                "SELECT severity, COUNT(*) as c FROM reports GROUP BY severity"
            ).fetchall():
                by_severity[row["severity"]] = row["c"]

            avg_conf = conn.execute(
                "SELECT AVG(confidence) as a FROM reports"
            ).fetchone()["a"] or 0.0

            unique_errors = conn.execute(
                "SELECT COUNT(DISTINCT error_type) as c FROM reports"
            ).fetchone()["c"]

            total_proposals = conn.execute(
                "SELECT SUM(proposals_count) as s FROM reports"
            ).fetchone()["s"] or 0

            latest = conn.execute(
                "SELECT created_at FROM reports ORDER BY created_at DESC LIMIT 1"
            ).fetchone()

            return {
                "total": total,
                "total_reports": total,
                "by_type": by_type,
                "by_severity": by_severity,
                "avg_confidence": min(avg_conf * 100, 100),
                "unique_error_types": unique_errors,
                "total_proposals": total_proposals,
                "latest_report_at": latest["created_at"] if latest else None,
            }
        finally:
            conn.close()


# ════════════════════════════════════════════════════════════════
#  Singleton
# ════════════════════════════════════════════════════════════════

_store: Optional[ReportStore] = None


def get_report_store():
    """Get or create the report-store singleton (PG or SQLite)."""
    global _store
    if _store is None:
        cfg = get_config()
        if cfg.database.type == "postgres":
            from database.pg_report_store import PgReportStore
            _store = PgReportStore()
        else:
            _store = ReportStore()
    return _store
