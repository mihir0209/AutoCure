"""Persistent incident store (SQLite) for grouped error triage."""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import get_config
from utils.redaction import redact_secrets, redact_value

VALID_STATUSES = {"new", "open", "acknowledged", "resolved", "muted"}
VALID_SEVERITIES = {"low", "medium", "high", "critical"}
_SEVERITY_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}
_MAX_SAMPLE_LOGS = 5


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_safe(value: Any) -> Any:
    """Convert JSON payloads into strictly finite, serializable values."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _json_dumps(value: Any) -> str:
    return json.dumps(_json_safe(value), ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def _json_loads(value: str, default: Any) -> Any:
    try:
        return _json_safe(json.loads(value))
    except Exception:
        return default


def _default_db_path() -> Path:
    path = Path(get_config().logs_path).parent / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path / "incidents.db"


class IncidentStore:
    """Small SQLite-backed incident repository with grouping and lifecycle."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path is not None else _default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), timeout=15, check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=15000")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incidents (
                    id TEXT PRIMARY KEY,
                    service_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    title TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    assignee TEXT,
                    environment TEXT NOT NULL DEFAULT '',
                    release TEXT NOT NULL DEFAULT '',
                    commit_sha TEXT NOT NULL DEFAULT '',
                    trace_id TEXT NOT NULL DEFAULT '',
                    occurrence_count INTEGER NOT NULL DEFAULT 1,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    resolved_at TEXT,
                    last_log_json TEXT NOT NULL,
                    sample_logs_json TEXT NOT NULL DEFAULT '[]',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(service_id, fingerprint)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_incidents_last_seen "
                "ON incidents(last_seen DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_incidents_service_status "
                "ON incidents(service_id, status)"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        item = dict(row)
        item["last_log"] = _json_loads(
            item.pop("last_log_json") or "{}", {})
        item["sample_logs"] = _json_loads(
            item.pop("sample_logs_json") or "[]", [])
        item["metadata"] = _json_loads(
            item.pop("metadata_json") or "{}", {})
        return item

    def record_incident(self, *, service_id: str, fingerprint: str, title: str,
                        severity: str, log_entry: Dict[str, Any],
                        environment: str = "", release: str = "",
                        commit_sha: str = "", trace_id: str = "",
                        timestamp: Optional[str] = None,
                        metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if severity not in VALID_SEVERITIES:
            severity = "medium"
        title = redact_secrets(title)
        environment = redact_secrets(environment)
        release = redact_secrets(release)
        commit_sha = redact_secrets(commit_sha)
        log_entry = redact_value(log_entry)
        metadata = redact_value(metadata) if metadata else metadata
        # Timestamps come from the server clock, never the client log event.
        now = _utc_now()
        serialized_log = _json_dumps(log_entry)
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                existing = self._conn.execute(
                    "SELECT * FROM incidents WHERE service_id = ? AND fingerprint = ?",
                    (service_id, fingerprint),
                ).fetchone()
                if existing is None:
                    incident_id = uuid.uuid4().hex[:12]
                    samples = [log_entry]
                    self._conn.execute(
                        """
                        INSERT INTO incidents (
                            id, service_id, fingerprint, title, severity, status,
                            assignee, environment, release, commit_sha, trace_id,
                            occurrence_count, first_seen, last_seen, resolved_at,
                            last_log_json, sample_logs_json, metadata_json,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'new', NULL, ?, ?, ?, ?, 1, ?, ?, NULL,
                                  ?, ?, ?, ?, ?)
                        """,
                        (
                            incident_id, service_id, fingerprint, title, severity,
                            environment, release, commit_sha, trace_id,
                            now, now, serialized_log,
                            _json_dumps(samples),
                            _json_dumps(metadata or {}),
                            now, now,
                        ),
                    )
                    row = self._conn.execute(
                        "SELECT * FROM incidents WHERE id = ?", (incident_id,)
                    ).fetchone()
                else:
                    samples = _json_loads(
                        existing["sample_logs_json"] or "[]", [])
                    if not isinstance(samples, list):
                        samples = []
                    samples.append(_json_safe(log_entry))
                    samples = samples[-_MAX_SAMPLE_LOGS:]
                    new_count = int(existing["occurrence_count"]) + 1
                    new_severity = existing["severity"]
                    if _SEVERITY_ORDER.get(severity, 0) > _SEVERITY_ORDER.get(new_severity, 0):
                        new_severity = severity
                    new_status = existing["status"]
                    if new_status == "resolved":
                        new_status = "open"
                    merged_metadata = _json_loads(
                        existing["metadata_json"] or "{}", {})
                    if not isinstance(merged_metadata, dict):
                        merged_metadata = {}
                    if metadata:
                        merged_metadata.update(_json_safe(metadata))
                    self._conn.execute(
                        """
                        UPDATE incidents
                           SET title = ?, severity = ?, status = ?, occurrence_count = ?,
                               last_seen = ?, resolved_at = NULL, last_log_json = ?,
                               sample_logs_json = ?, metadata_json = ?,
                               environment = CASE WHEN ? != '' THEN ? ELSE environment END,
                               release = CASE WHEN ? != '' THEN ? ELSE release END,
                               commit_sha = CASE WHEN ? != '' THEN ? ELSE commit_sha END,
                               trace_id = CASE WHEN ? != '' THEN ? ELSE trace_id END,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (
                            title, new_severity, new_status, new_count, now,
                            serialized_log,
                            _json_dumps(samples),
                            _json_dumps(merged_metadata),
                            environment, environment,
                            release, release,
                            commit_sha, commit_sha,
                            trace_id, trace_id,
                            now, existing["id"],
                        ),
                    )
                    row = self._conn.execute(
                        "SELECT * FROM incidents WHERE id = ?", (existing["id"],)
                    ).fetchone()
                self._conn.commit()
            except Exception:
                try:
                    self._conn.rollback()
                except Exception:
                    pass
                raise
            return self._row_to_dict(row)

    def get_incident(self, incident_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM incidents WHERE id = ?", (incident_id,)
            ).fetchone()
            return self._row_to_dict(row) if row is not None else None

    def get_incident_by_fingerprint(self, service_id: str,
                                    fingerprint: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM incidents WHERE service_id = ? AND fingerprint = ?",
                (service_id, fingerprint),
            ).fetchone()
            return self._row_to_dict(row) if row is not None else None

    def list_incidents(self, *, service_id: Optional[str] = None,
                       status: Optional[str] = None,
                       severity: Optional[str] = None,
                       limit: int = 100, offset: int = 0,
                       service_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        safe_limit = max(1, min(int(limit), 500))
        safe_offset = max(0, int(offset))
        if service_ids is not None and not service_ids:
            return {"incidents": [], "total": 0,
                    "limit": safe_limit, "offset": safe_offset}
        clauses = []
        params: List[Any] = []
        if service_id:
            clauses.append("service_id = ?")
            params.append(service_id)
        elif service_ids is not None:
            placeholders = ",".join("?" for _ in service_ids)
            clauses.append(f"service_id IN ({placeholders})")
            params.extend(service_ids)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if severity:
            clauses.append("severity = ?")
            params.append(severity)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) AS n FROM incidents{where}", tuple(params)
            ).fetchone()["n"]
            rows = self._conn.execute(
                f"SELECT * FROM incidents{where} ORDER BY last_seen DESC, id ASC "
                "LIMIT ? OFFSET ?",
                (*params, safe_limit, safe_offset),
            ).fetchall()
        return {
            "incidents": [self._row_to_dict(row) for row in rows],
            "total": int(total),
            "limit": safe_limit,
            "offset": safe_offset,
        }

    def update_incident(self, incident_id: str, *, status: Optional[str] = None,
                        severity: Optional[str] = None,
                        assignee: Optional[str] = None,
                        clear_assignee: bool = False,
                        metadata: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        if status is not None and status not in VALID_STATUSES:
            raise ValueError("Invalid incident status")
        if severity is not None and severity not in VALID_SEVERITIES:
            raise ValueError("Invalid incident severity")
        if assignee is not None and (not isinstance(assignee, str) or len(assignee) > 128):
            raise ValueError("Invalid assignee")
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                existing = self._conn.execute(
                    "SELECT * FROM incidents WHERE id = ?", (incident_id,)
                ).fetchone()
                if existing is None:
                    self._conn.rollback()
                    return None
                now = _utc_now()
                new_status = status if status is not None else existing["status"]
                new_severity = severity if severity is not None else existing["severity"]
                new_assignee = existing["assignee"]
                if clear_assignee:
                    new_assignee = None
                elif assignee is not None:
                    new_assignee = assignee
                merged_metadata = _json_loads(
                    existing["metadata_json"] or "{}", {})
                if not isinstance(merged_metadata, dict):
                    merged_metadata = {}
                if metadata:
                    merged_metadata.update(_json_safe(redact_value(metadata)))
                resolved_at = existing["resolved_at"]
                if new_status == "resolved" and not resolved_at:
                    resolved_at = now
                elif new_status != "resolved":
                    resolved_at = None
                self._conn.execute(
                    """
                    UPDATE incidents
                       SET status = ?, severity = ?, assignee = ?, resolved_at = ?,
                           metadata_json = ?, updated_at = ?
                     WHERE id = ?
                    """,
                    (
                        new_status, new_severity, new_assignee, resolved_at,
                        _json_dumps(merged_metadata),
                        now, incident_id,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM incidents WHERE id = ?", (incident_id,)
                ).fetchone()
                self._conn.commit()
            except Exception:
                try:
                    self._conn.rollback()
                except Exception:
                    pass
                raise
            return self._row_to_dict(row)

    def delete_for_service(self, service_id: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM incidents WHERE service_id = ?", (service_id,)
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute(
                "SELECT COUNT(*) AS n FROM incidents").fetchone()["n"])


_store: Optional[IncidentStore] = None
_store_lock = threading.Lock()


def get_incident_store() -> IncidentStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = IncidentStore()
        return _store


def close_incident_store() -> None:
    global _store
    with _store_lock:
        if _store is not None:
            _store.close()
            _store = None


def reset_incident_store_for_tests(path: Optional[Path] = None) -> IncidentStore:
    global _store
    with _store_lock:
        if _store is not None:
            _store.close()
        _store = IncidentStore(path)
        return _store
