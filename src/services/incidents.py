"""Incident fingerprinting, recording and lifecycle helpers."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, Optional

from database.incident_store import get_incident_store
from observability import observe_incident
from services.notifications import (
    dispatch_incident_notifications_sync, schedule_incident_notification,
)
from utils.models import LogEntry

_INCIDENT_LEVELS = {"ERROR", "FATAL", "CRITICAL"}
_EXCEPTION_RE = re.compile(r"\b([A-Za-z_][\w.]*(?:Error|Exception|Warning|Exit))\b")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}\b")
_ISO_TIME_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?z?\b",
                          re.IGNORECASE)
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{8,}\b")
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_SPACE_RE = re.compile(r"\s+")


def severity_for_log(level: str) -> str:
    level = (level or "").upper()
    if level in {"FATAL", "CRITICAL"}:
        return "critical"
    if level == "ERROR":
        return "high"
    if level == "WARNING":
        return "medium"
    return "low"


def normalize_message(message: str) -> str:
    text = (message or "").splitlines()[0] if message else ""
    text = _UUID_RE.sub("<uuid>", text)
    text = _ISO_TIME_RE.sub("<time>", text)
    text = _HEX_RE.sub("<hex>", text)
    text = _replace_quoted_values(text)
    text = _NUMBER_RE.sub("<n>", text)
    text = _SPACE_RE.sub(" ", text).strip().lower()
    return text[:180]


def _replace_quoted_values(text: str) -> str:
    """Replace quoted spans without regex backtracking on escaped characters."""
    parts = []
    index = 0
    while index < len(text):
        quote = text[index]
        if quote not in ("'", '"'):
            parts.append(quote)
            index += 1
            continue
        start = index
        index += 1
        escaped = False
        while index < len(text):
            char = text[index]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                parts.append("<value>")
                index += 1
                break
            index += 1
        else:
            parts.append(text[start:])
    return "".join(parts)


def fingerprint_log(service_id: str, log_entry: LogEntry) -> str:
    message = log_entry.message or ""
    match = _EXCEPTION_RE.search(message)
    error_type = match.group(1) if match else (log_entry.level or "error").lower()
    source = (log_entry.source_file or "").replace("\\", "/")
    if source:
        parts = [part for part in source.split("/") if part]
        source = "/".join(parts[-2:])
    basis = "|".join([
        service_id,
        error_type,
        source,
        normalize_message(message),
    ])
    return hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:24]


def incident_title(log_entry: LogEntry) -> str:
    first_line = (log_entry.message or "Application error").splitlines()[0].strip()
    if not first_line:
        first_line = f"{log_entry.level or 'ERROR'} event"
    return first_line[:160]


def is_incident_log(log_entry: LogEntry) -> bool:
    return (log_entry.level or "").upper() in _INCIDENT_LEVELS


def redact_log_entry(log_entry: LogEntry) -> LogEntry:
    """Return a copy of a log entry with secret-like fields masked."""
    from utils.redaction import redact_secrets, redact_value
    update = {}
    if log_entry.message:
        update["message"] = redact_secrets(log_entry.message)
    if log_entry.stack_trace:
        update["stack_trace"] = redact_secrets(log_entry.stack_trace)
    if log_entry.metadata:
        update["metadata"] = redact_value(log_entry.metadata)
    if log_entry.payload:
        update["payload"] = redact_value(log_entry.payload)
    return log_entry.model_copy(update=update) if update else log_entry


def record_log_incident(service_id: str, log_entry: LogEntry, *,
                        environment: str = "", release: str = "",
                        commit_sha: str = "", trace_id: str = "",
                        metadata: Optional[Dict[str, Any]] = None,
                        notify: bool = True) -> Optional[Dict[str, Any]]:
    if not is_incident_log(log_entry):
        return None
    from utils.redaction import redact_value
    redacted_entry = redact_log_entry(log_entry)
    entry_data = redact_value(redacted_entry.model_dump(mode="json"))
    store = get_incident_store()
    fingerprint = fingerprint_log(service_id, redacted_entry)
    existing = store.get_incident_by_fingerprint(service_id, fingerprint)
    was_resolved = bool(existing and existing.get("status") == "resolved")
    incident = store.record_incident(
        service_id=service_id,
        fingerprint=fingerprint,
        title=incident_title(redacted_entry),
        severity=severity_for_log(redacted_entry.level),
        log_entry=entry_data,
        environment=environment,
        release=release,
        commit_sha=commit_sha,
        trace_id=trace_id,
        timestamp=entry_data.get("timestamp"),
        metadata=redact_value(metadata) if metadata else metadata,
    )
    created = incident.get("occurrence_count") == 1
    event = "created" if created else "updated"
    observe_incident(event, incident.get("severity", "unknown"))
    if notify:
        if created:
            schedule_incident_notification(incident, event="incident.created")
        elif was_resolved and incident.get("status") == "open":
            schedule_incident_notification(incident, event="incident.reopened")
    return incident


def incident_status_event(incident: Dict[str, Any],
                          previous_status: Optional[str]) -> Optional[str]:
    status = incident.get("status")
    if not previous_status or not status or status == previous_status:
        return None
    return {
        "resolved": "incident.resolved",
        "acknowledged": "incident.acknowledged",
        "muted": "incident.muted",
        "open": ("incident.reopened" if previous_status == "resolved"
                 else "incident.updated"),
    }.get(status, "incident.updated")


def schedule_incident_status_notification(
        incident: Dict[str, Any], previous_status: Optional[str]):
    event = incident_status_event(incident, previous_status)
    if event is None:
        return None
    return schedule_incident_notification(incident, event=event)


def dispatch_incident_status_notification(
        incident: Dict[str, Any], previous_status: Optional[str]):
    event = incident_status_event(incident, previous_status)
    if event is None:
        return []
    return dispatch_incident_notifications_sync(incident, event=event)
