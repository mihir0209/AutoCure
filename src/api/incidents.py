"""Incident triage API endpoints."""

from __future__ import annotations

import importlib
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from database.incident_store import (
    VALID_SEVERITIES, VALID_STATUSES, get_incident_store,
)
from services.incidents import schedule_incident_status_notification


router = APIRouter(tags=["Incidents"])


class IncidentPatch(BaseModel):
    status: Optional[str] = None
    severity: Optional[str] = None
    assignee: Optional[str] = Field(default=None, max_length=128)
    clear_assignee: bool = False
    metadata: Optional[dict] = None


def _main_module():
    return importlib.import_module("main")


def _visible_service_ids(request: Request) -> Optional[set[str]]:
    """Return None when unrestricted (trusted-local/admin), else visible IDs."""
    main = _main_module()
    if getattr(main, "PROFILE", "production") != "production":
        return None
    caller = main._get_user(request)
    if caller is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    if getattr(caller, "role", "") == "admin":
        return None
    return set(main._visible_user_ids(caller))


def _authorize_incident(request: Request, incident: dict) -> None:
    visible = _visible_service_ids(request)
    if visible is not None and incident.get("service_id") not in visible:
        raise HTTPException(status_code=404, detail="Incident not found")


@router.get("/api/v1/incidents")
async def list_incidents(
    request: Request,
    service_id: Optional[str] = None,
    status: Optional[str] = None,
    severity: Optional[str] = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    if status is not None and status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid incident status")
    if severity is not None and severity not in VALID_SEVERITIES:
        raise HTTPException(status_code=400, detail="Invalid incident severity")
    visible = _visible_service_ids(request)
    service_ids = None
    if visible is not None:
        if service_id is not None:
            if service_id not in visible:
                return {"incidents": [], "total": 0, "limit": limit, "offset": offset}
        else:
            service_ids = sorted(visible)
    return get_incident_store().list_incidents(
        service_id=service_id, status=status, severity=severity,
        limit=limit, offset=offset, service_ids=service_ids,
    )


@router.get("/api/v1/incidents/{incident_id}")
async def get_incident(incident_id: str, request: Request):
    incident = get_incident_store().get_incident(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    _authorize_incident(request, incident)
    return incident


@router.patch("/api/v1/incidents/{incident_id}")
async def update_incident(incident_id: str, body: IncidentPatch,
                          request: Request):
    store = get_incident_store()
    existing = store.get_incident(incident_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    _authorize_incident(request, existing)
    clear_assignee = body.clear_assignee or body.assignee == ""
    assignee = None if clear_assignee else body.assignee
    try:
        updated = store.update_incident(
            incident_id, status=body.status, severity=body.severity,
            assignee=assignee, clear_assignee=clear_assignee,
            metadata=body.metadata,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if updated is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    schedule_incident_status_notification(updated, existing.get("status"))
    return updated
