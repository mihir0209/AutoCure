"""Observability endpoints: Prometheus metrics and readiness probe."""

from __future__ import annotations

import asyncio
import hmac
import importlib
import os

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from observability import prometheus_payload


router = APIRouter(tags=["System"])


def _metrics_authorized(request: Request) -> bool:
    main = importlib.import_module("main")
    if getattr(main, "PROFILE", "production") != "production":
        return True
    expected = os.getenv("AUTOCURE_METRICS_TOKEN", "").strip()
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if expected and supplied and hmac.compare_digest(
            expected.encode("utf-8"), supplied.encode("utf-8")):
        return True
    session_token = request.cookies.get("session_token")
    user = main._auth.get_session(session_token) if session_token else None
    return bool(user is not None and getattr(user, "role", "") == "admin")


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request):
    if not _metrics_authorized(request):
        raise HTTPException(status_code=401, detail="Metrics authentication required")
    return PlainTextResponse(
        prometheus_payload(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@router.get("/readyz", include_in_schema=False)
async def readyz():
    details = {}
    try:
        from database.incident_store import get_incident_store
        get_incident_store().count()
        details["incidents"] = "ok"
    except Exception as exc:
        details["incidents"] = type(exc).__name__
        return JSONResponse({"status": "not_ready", "checks": details}, status_code=503)
    try:
        from database.report_store import get_report_store
        get_report_store().count()
        details["reports"] = "ok"
    except Exception as exc:
        details["reports"] = type(exc).__name__
        return JSONResponse({"status": "not_ready", "checks": details}, status_code=503)
    try:
        from database.job_store import get_job_store
        get_job_store().list_jobs(limit=1)
        details["jobs"] = "ok"
    except Exception as exc:
        details["jobs"] = type(exc).__name__
        return JSONResponse({"status": "not_ready", "checks": details}, status_code=503)
    try:
        from database.redis_service import redis_service
        if getattr(redis_service, "_initialized", False) and getattr(
                redis_service, "redis", None) is not None:
            await asyncio.wait_for(redis_service.redis.ping(), timeout=1.0)
            details["redis"] = "ok"
        else:
            main = importlib.import_module("main")
            if getattr(getattr(main, "config", None), "workers", 1) > 1:
                details["redis"] = "required"
                return JSONResponse({"status": "not_ready", "checks": details},
                                    status_code=503)
            details["redis"] = "not_configured"
    except Exception as exc:
        details["redis"] = type(exc).__name__
        return JSONResponse({"status": "not_ready", "checks": details}, status_code=503)
    return {"status": "ready", "checks": details}
