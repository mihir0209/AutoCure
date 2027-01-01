"""OTLP JSON ingestion helpers (OpenTelemetry logs and traces)."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from access_control import valid_service_id
from utils.models import LogEntry

MAX_OTLP_RECORDS = 1000
_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_HEX16_RE = re.compile(r"^[0-9a-fA-F]{16}$")


def _trace_id(value: Any) -> str:
    if isinstance(value, str) and _HEX32_RE.fullmatch(value.strip()):
        candidate = value.strip().lower()
        if candidate != "0" * 32:
            return candidate
    return ""


def _span_id(value: Any) -> str:
    if isinstance(value, str) and _HEX16_RE.fullmatch(value.strip()):
        candidate = value.strip().lower()
        if candidate != "0" * 16:
            return candidate
    return ""


def otlp_value(value: Any, *, _depth: int = 0) -> Any:
    """Unwrap an OTLP AnyValue JSON object or return a scalar."""
    if _depth > 64:
        return None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if not isinstance(value, dict):
        return value
    if "stringValue" in value:
        return value["stringValue"]
    if "boolValue" in value:
        return bool(value["boolValue"])
    if "intValue" in value:
        try:
            return int(value["intValue"])
        except (TypeError, ValueError, OverflowError):
            return value["intValue"]
    if "doubleValue" in value:
        try:
            number = float(value["doubleValue"])
        except (TypeError, ValueError, OverflowError):
            return value["doubleValue"]
        return number if math.isfinite(number) else None
    if "bytesValue" in value:
        return value["bytesValue"]
    if "arrayValue" in value:
        array_value = value.get("arrayValue")
        if not isinstance(array_value, dict):
            return []
        values = array_value.get("values", [])
        if not isinstance(values, list):
            return []
        return [otlp_value(item, _depth=_depth + 1) for item in values]
    if "kvlistValue" in value:
        kvlist_value = value.get("kvlistValue")
        if not isinstance(kvlist_value, dict):
            return {}
        return otlp_attributes(kvlist_value.get("values", []),
                               _depth=_depth + 1)
    return None


def otlp_attributes(attributes: Any, *, _depth: int = 0) -> Dict[str, Any]:
    if _depth > 64:
        return {}
    if not isinstance(attributes, list):
        return {}
    result: Dict[str, Any] = {}
    for item in attributes:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if not isinstance(key, str) or not key or len(key) > 256:
            continue
        result[key] = otlp_value(item.get("value"), _depth=_depth + 1)
    return result


def _service_id(resource: Dict[str, Any]) -> Optional[str]:
    candidate = (resource.get("autocure.service_id")
                 or resource.get("service.name") or resource.get("service_id"))
    if isinstance(candidate, str) and valid_service_id(candidate) and len(candidate) <= 128:
        return candidate
    return None


def _release_context(resource: Dict[str, Any]) -> Tuple[str, str, str]:
    environment = (resource.get("deployment.environment.name")
                   or resource.get("deployment.environment")
                   or resource.get("autocure.environment") or "")
    release = (resource.get("autocure.release")
               or resource.get("service.version") or "")
    commit = (resource.get("vcs.ref.head.revision")
              or resource.get("git.commit.sha")
              or resource.get("autocure.commit_sha") or "")
    return (str(environment)[:128], str(release)[:128], str(commit)[:128])


def _severity(severity_text: Any, severity_number: Any) -> str:
    if isinstance(severity_text, str) and severity_text.strip():
        text = severity_text.strip().upper()
        aliases = {
            "TRACE": "DEBUG", "DEBUG": "DEBUG", "INFO": "INFO",
            "WARN": "WARNING", "WARNING": "WARNING",
            "ERROR": "ERROR", "FATAL": "FATAL", "CRITICAL": "CRITICAL",
        }
        if text in aliases:
            return aliases[text]
        if text.startswith("WARN"):
            return "WARNING"
        if text.startswith("ERR"):
            return "ERROR"
        if text.startswith("FATAL") or text.startswith("CRIT"):
            return "FATAL"
    try:
        number = int(severity_number)
    except (TypeError, ValueError):
        number = 9
    if number >= 21:
        return "FATAL"
    if number >= 17:
        return "ERROR"
    if number >= 13:
        return "WARNING"
    if number >= 9:
        return "INFO"
    return "DEBUG"


def _timestamp(nanos: Any) -> datetime:
    try:
        value = int(nanos)
        if value > 0:
            # Nanoseconds since Unix epoch.
            return datetime.fromtimestamp(value / 1_000_000_000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return datetime.now(timezone.utc)


def _string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def decode_otlp_logs(payload: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Decode OTLP JSON logs into normalized records.

    Returns (records, errors). Each record contains service_id, log_entry,
    environment, release, commit_sha and trace_id.
    """
    if (not isinstance(payload, dict)
            or "resourceLogs" not in payload
            or not isinstance(payload.get("resourceLogs"), list)):
        raise ValueError("Invalid OTLP logs payload")
    records: List[Dict[str, Any]] = []
    errors: List[str] = []
    resource_logs = payload.get("resourceLogs") or []
    for resource_log in resource_logs:
        if not isinstance(resource_log, dict):
            errors.append("invalid resourceLogs item")
            continue
        resource_obj = resource_log.get("resource")
        if resource_obj is None:
            resource_obj = {}
        if not isinstance(resource_obj, dict):
            errors.append("invalid resource")
            continue
        resource = otlp_attributes(resource_obj.get("attributes", []))
        service_id = _service_id(resource)
        environment, release, commit_sha = _release_context(resource)
        scope_logs = resource_log.get("scopeLogs") or []
        if not isinstance(scope_logs, list):
            errors.append("invalid scopeLogs")
            continue
        for scope_log in scope_logs:
            if not isinstance(scope_log, dict):
                errors.append("invalid scopeLogs item")
                continue
            log_records = scope_log.get("logRecords") or []
            if not isinstance(log_records, list):
                errors.append("invalid logRecords")
                continue
            for record in log_records:
                if len(records) >= MAX_OTLP_RECORDS:
                    errors.append("record limit exceeded")
                    return records, errors
                if not isinstance(record, dict):
                    errors.append("invalid log record")
                    continue
                if not service_id:
                    errors.append("missing or invalid service.name")
                    continue
                attrs = otlp_attributes(record.get("attributes", []))
                body = otlp_value(record.get("body"))
                exception_type = attrs.get("exception.type")
                exception_message = attrs.get("exception.message")
                message = _string(body) if body is not None else ""
                if not message:
                    message = _string(exception_message or exception_type or "OTLP log")
                if exception_type and str(exception_type) not in message:
                    message = f"{exception_type}: {message}"
                stack_trace = attrs.get("exception.stacktrace")
                if stack_trace is not None:
                    stack_trace = _string(stack_trace)
                source_file = attrs.get("code.filepath") or attrs.get("exception.source.file")
                line_number = attrs.get("code.lineno")
                try:
                    line_number = int(line_number) if line_number is not None else None
                except (TypeError, ValueError):
                    line_number = None
                trace_id = _trace_id(record.get("traceId") or attrs.get("trace.id"))
                span_id = _span_id(record.get("spanId"))
                scope = scope_log.get("scope")
                scope = scope if isinstance(scope, dict) else {}
                metadata = {
                    "otlp_attributes": attrs,
                    "scope": str(scope.get("name", ""))[:256],
                    "trace_id": trace_id,
                    "span_id": span_id,
                }
                log_entry = LogEntry(
                    timestamp=_timestamp(
                        record.get("timeUnixNano") or record.get("observedTimeUnixNano")),
                    level=_severity(record.get("severityText"), record.get("severityNumber")),
                    message=message[:8192],
                    source=service_id,
                    source_file=str(source_file)[:512] if source_file else None,
                    line_number=line_number,
                    stack_trace=stack_trace[:16384] if stack_trace else None,
                    metadata=metadata,
                    user_id=service_id,
                )
                records.append({
                    "service_id": service_id,
                    "log_entry": log_entry,
                    "environment": environment,
                    "release": release,
                    "commit_sha": commit_sha,
                    "trace_id": trace_id,
                })
    return records, errors


def decode_otlp_traces(payload: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Convert OTLP JSON trace spans with error/exception signals into logs."""
    if (not isinstance(payload, dict)
            or "resourceSpans" not in payload
            or not isinstance(payload.get("resourceSpans"), list)):
        raise ValueError("Invalid OTLP traces payload")
    records: List[Dict[str, Any]] = []
    errors: List[str] = []
    resource_spans = payload.get("resourceSpans") or []
    for resource_span in resource_spans:
        if not isinstance(resource_span, dict):
            errors.append("invalid resourceSpans item")
            continue
        resource_obj = resource_span.get("resource")
        if resource_obj is None:
            resource_obj = {}
        if not isinstance(resource_obj, dict):
            errors.append("invalid resource")
            continue
        resource = otlp_attributes(resource_obj.get("attributes", []))
        service_id = _service_id(resource)
        environment, release, commit_sha = _release_context(resource)
        scope_spans = resource_span.get("scopeSpans") or []
        if not isinstance(scope_spans, list):
            errors.append("invalid scopeSpans")
            continue
        for scope_span in scope_spans:
            if not isinstance(scope_span, dict):
                errors.append("invalid scopeSpans item")
                continue
            spans = scope_span.get("spans") or []
            if not isinstance(spans, list):
                errors.append("invalid spans")
                continue
            for span in spans:
                if len(records) >= MAX_OTLP_RECORDS:
                    errors.append("record limit exceeded")
                    return records, errors
                if not isinstance(span, dict):
                    errors.append("invalid span")
                    continue
                if not service_id:
                    errors.append("missing or invalid service.name")
                    continue
                attrs = otlp_attributes(span.get("attributes", []))
                status = span.get("status") or {}
                status_code = status.get("code") if isinstance(status, dict) else None
                try:
                    is_error = int(status_code) == 2
                except (TypeError, ValueError):
                    is_error = str(status_code).upper() in {"ERROR", "STATUS_CODE_ERROR"}
                exceptions = []
                events = span.get("events") or []
                if not isinstance(events, list):
                    events = []
                for event in events:
                    if not isinstance(event, dict):
                        continue
                    event_attrs = otlp_attributes(event.get("attributes", []))
                    if event.get("name") == "exception" or "exception.type" in event_attrs:
                        exceptions.append(event_attrs)
                        is_error = True
                if not is_error:
                    continue
                exception = exceptions[0] if exceptions else {}
                exception_type = attrs.get("exception.type") or exception.get("exception.type")
                exception_message = (attrs.get("exception.message")
                                     or exception.get("exception.message"))
                span_name = _string(span.get("name") or "unnamed span")
                if exception_type or exception_message:
                    message = f"{exception_type or 'Exception'}: {exception_message or ''}".strip()
                else:
                    message = f"Span failed: {span_name}"
                stack_trace = (attrs.get("exception.stacktrace")
                               or exception.get("exception.stacktrace"))
                source_file = attrs.get("code.filepath") or attrs.get("file.path")
                line_number = attrs.get("code.lineno")
                try:
                    line_number = int(line_number) if line_number is not None else None
                except (TypeError, ValueError):
                    line_number = None
                trace_id = _trace_id(span.get("traceId"))
                span_id = _span_id(span.get("spanId"))
                parent_span_id = _span_id(span.get("parentSpanId"))
                scope = scope_span.get("scope")
                scope = scope if isinstance(scope, dict) else {}
                metadata = {
                    "otlp_attributes": attrs,
                    "span_name": span_name,
                    "span_id": span_id,
                    "parent_span_id": parent_span_id,
                    "trace_id": trace_id,
                    "scope": str(scope.get("name", ""))[:256],
                }
                log_entry = LogEntry(
                    timestamp=_timestamp(span.get("endTimeUnixNano")
                                         or span.get("startTimeUnixNano")),
                    level="ERROR",
                    message=message[:8192],
                    source=service_id,
                    source_file=str(source_file)[:512] if source_file else None,
                    line_number=line_number,
                    stack_trace=_string(stack_trace)[:16384] if stack_trace else None,
                    metadata=metadata,
                    user_id=service_id,
                )
                records.append({
                    "service_id": service_id,
                    "log_entry": log_entry,
                    "environment": environment,
                    "release": release,
                    "commit_sha": commit_sha,
                    "trace_id": trace_id,
                })
    return records, errors
