"""OTLP HTTP JSON ingestion routes for logs and traces."""

from __future__ import annotations

import importlib
import json
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from database.incident_store import get_incident_store
from observability import get_request_id, get_trace_id, metrics
from services.incidents import (
    fingerprint_log, record_log_incident, redact_log_entry,
)
from services.otlp import decode_otlp_logs, decode_otlp_traces


router = APIRouter(tags=["Ingestion"])
MAX_ANALYSIS_JOBS_PER_BATCH = 5


def _main_module():
    return importlib.import_module("main")


def _bearer_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ""


def _authenticate_ingestion(request: Request) -> Optional[str]:
    """Authenticate a production service token before reading the request body."""
    main = _main_module()
    token = _bearer_token(request)
    if main.PROFILE != "production":
        return None
    if not token or not main.valid_service_token_format(token):
        raise HTTPException(status_code=401, detail="Service token required")
    record = main._auth.verify_service_token(token)
    if record is None:
        raise HTTPException(status_code=401, detail="Invalid service token")
    if main._production_service_token_auth(token, record.service_id) is None:
        raise HTTPException(status_code=401, detail="Invalid service token")
    return record.service_id


async def _read_otlp_body(request: Request) -> dict:
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type and content_type not in {"application/json", "application/otlp+json"}:
        raise HTTPException(
            status_code=415,
            detail="OTLP JSON is required; configure the OTLP/HTTP JSON exporter",
        )
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError,
            RecursionError, MemoryError):
        raise HTTPException(status_code=400, detail="Invalid JSON body") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid OTLP payload")
    return payload


async def _ingest(request: Request, *, traces: bool):
    main = _main_module()
    authorized_service = _authenticate_ingestion(request)
    payload = await _read_otlp_body(request)
    try:
        records, errors = (decode_otlp_traces(payload) if traces
                           else decode_otlp_logs(payload))
    except (ValueError, TypeError, AttributeError,
            RecursionError, MemoryError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "Invalid OTLP payload"
        raise HTTPException(status_code=400, detail=detail) from None
    service_ids = sorted({record["service_id"] for record in records})
    if authorized_service is not None and any(
            service_id != authorized_service for service_id in service_ids):
        raise HTTPException(status_code=401, detail="Invalid service token")
    metric_service = (service_ids[0] if service_ids
                      else authorized_service or "unknown")
    limit = getattr(main.config.rate_limits, "otlp_requests_per_minute", 600)
    allowed, _ = await main._rate_check(metric_service, "otlp", limit, 60)
    if not allowed:
        return JSONResponse(
            {"detail": "Rate limit exceeded"}, status_code=429,
            headers={"Retry-After": "60"},
        )
    request_id = get_request_id() or ""
    request_trace_id = get_trace_id() or ""
    queued_fingerprints: set[str] = set()
    attempted_jobs = 0
    applied = 0
    for record in records:
        service_id = record["service_id"]
        trace_id = record.get("trace_id") or request_trace_id
        metadata = dict(record["log_entry"].metadata or {})
        if trace_id:
            metadata["trace_id"] = trace_id
        if request_id:
            metadata["request_id"] = request_id
        log_entry = record["log_entry"].model_copy(update={"metadata": metadata})
        bounded = main.manager.add_log(service_id, log_entry)
        fingerprint = fingerprint_log(service_id, redact_log_entry(bounded))
        try:
            existing_before = get_incident_store().get_incident_by_fingerprint(
                service_id, fingerprint)
        except Exception:
            existing_before = None
        was_resolved = bool(
            existing_before and existing_before.get("status") == "resolved")
        incident = None
        try:
            incident = record_log_incident(
                service_id, bounded,
                environment=record.get("environment", ""),
                release=record.get("release", ""),
                commit_sha=record.get("commit_sha", ""),
                trace_id=trace_id,
                metadata=metadata,
            )
        except Exception as exc:
            main.logger.warning("OTLP incident record failed: %s", type(exc).__name__)
        try:
            main.manager.schedule(main.manager.broadcast_dashboard({
                "type": "log",
                "user_id": service_id,
                "level": bounded.level,
                "message": main.truncate_text(
                    bounded.message, min(300, main.config.max_log_message_bytes)),
                "timestamp": bounded.timestamp.isoformat(),
                "source_file": main.truncate_text(bounded.source_file, 256),
            }))
        except Exception:
            pass
        actionable_error = (bounded.level.upper() in {"ERROR", "FATAL", "CRITICAL"}
                            and not main._is_non_actionable_log(bounded))
        is_new_incident = incident is None or incident.get("occurrence_count") == 1
        reopened = bool(
            was_resolved and incident and incident.get("status") == "open")
        if (actionable_error and (is_new_incident or reopened)
                and attempted_jobs < MAX_ANALYSIS_JOBS_PER_BATCH
                and fingerprint not in queued_fingerprints):
            queued_fingerprints.add(fingerprint)
            attempted_jobs += 1
            await _queue_analysis_if_error(
                main, service_id, bounded,
                trace_id=trace_id, request_id=request_id)
        metrics.inc("autocure_otlp_records_total", 1,
                    {"signal": "traces" if traces else "logs"})
        applied += 1
    rejected = len(errors)
    response = {"partialSuccess": {}}
    if rejected:
        response["partialSuccess"] = {
            "rejectedLogRecords" if not traces else "rejectedSpans": rejected,
            "errorMessage": "; ".join(errors[:5])[:512],
        }
    return response


async def _queue_analysis_if_error(main, service_id: str, bounded, *,
                                   trace_id: str = "",
                                   request_id: str = "") -> bool:
    if bounded.level.upper() not in {"ERROR", "FATAL", "CRITICAL"}:
        return False
    if main._is_non_actionable_log(bounded):
        return False
    limit = getattr(main.config.rate_limits, "otlp_analysis_jobs_per_minute", 30)
    allowed, _ = await main._rate_check(service_id, "otlp_analysis", limit, 60)
    if not allowed:
        return False
    registration = main.user_registrations.get(service_id)
    target = main._job_registration_target(registration) if registration else ""
    scope_key = service_id if registration else ""
    try:
        payload = main._normalize_job_payload(
            main.ANALYSIS_JOB_KIND,
            {
                "user_id": service_id,
                "registration_target": target,
                "log_entry": bounded.model_dump(mode="json"),
                "trace_id": trace_id,
                "request_id": request_id,
            },
            truncate=True,
        )
        owner = main._new_job_owner()
        job = main.get_job_store().enqueue_claimed(
            main.ANALYSIS_JOB_KIND, payload, subject_id="",
            scope_key=scope_key, idempotency_key=None, owner=owner,
            lease_seconds=main.JOB_LEASE_SECONDS,
            max_attempts=main.JOB_MAX_ATTEMPTS,
        )
    except Exception as exc:
        main.logger.warning("OTLP analysis queue failed: %s", type(exc).__name__)
        return False
    if job.status == "running" and job.lease_owner == owner:
        main.manager.schedule(main._run_claimed_job(job.job_id, owner, [False]))
        return True
    return False


@router.post("/v1/logs")
async def ingest_otlp_logs(request: Request):
    return await _ingest(request, traces=False)


@router.post("/v1/traces")
async def ingest_otlp_traces(request: Request):
    return await _ingest(request, traces=True)
