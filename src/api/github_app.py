"""GitHub App configuration and check-run API routes."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from services.github_app import (
    GitHubAppClient, get_github_app_config, install_url, is_configured,
)


router = APIRouter(tags=["GitHub"])


class CheckRunRequest(BaseModel):
    repo: str = Field(min_length=3, max_length=256)
    head_sha: str = Field(min_length=7, max_length=64)
    name: str = Field(default="AutoCure Analysis", max_length=100)
    summary: str = Field(default="", max_length=65000)
    conclusion: Optional[str] = None
    details_url: Optional[str] = Field(default=None, max_length=2048)
    installation_id: Optional[str] = None
    token: Optional[str] = None


@router.get("/api/v1/github/app")
async def github_app_status():
    config = get_github_app_config()
    return {
        "configured": is_configured(),
        "install_configured": bool(config.slug),
        "app_id": config.app_id or None,
        "slug": config.slug or None,
        "install_url": install_url(),
    }


@router.post("/api/v1/github/app/check-run")
async def create_github_check_run(body: CheckRunRequest):
    if body.token is None and not is_configured():
        raise HTTPException(status_code=503, detail="GitHub App is not configured")
    try:
        result = await GitHubAppClient().create_check_run(
            body.repo, body.head_sha, name=body.name, summary=body.summary,
            conclusion=body.conclusion, details_url=body.details_url,
            installation_id=body.installation_id, token=body.token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as exc:
        raise HTTPException(status_code=502,
                            detail=f"GitHub check run failed: {type(exc).__name__}") from None
    return {"status": "created", "check_run_id": result.get("id")}
