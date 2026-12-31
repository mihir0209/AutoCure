"""GitHub App authentication and Checks API helpers."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional
from urllib.parse import quote

import httpx
from jose import jwt


GITHUB_API_URL = "https://api.github.com"
_INSTALLATION_RE = re.compile(r"^[0-9]{1,20}$")
_REPO_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_CONCLUSIONS = frozenset({
    "success", "failure", "neutral", "cancelled", "skipped",
    "timed_out", "action_required", "stale",
})


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _private_key() -> str:
    return _env("GITHUB_APP_PRIVATE_KEY").replace("\\n", "\n")


@dataclass(frozen=True)
class GitHubAppConfig:
    app_id: str
    slug: str
    private_key: str
    webhook_secret: str = ""

    @property
    def jwt_configured(self) -> bool:
        return bool(self.app_id and self.private_key)

    @property
    def install_configured(self) -> bool:
        return bool(self.slug)

    @property
    def configured(self) -> bool:
        # Installation tokens and check runs only need the App id and key;
        # the slug is only used to build the human-facing install URL.
        return self.jwt_configured


def get_github_app_config() -> GitHubAppConfig:
    return GitHubAppConfig(
        app_id=_env("GITHUB_APP_ID"),
        slug=_env("GITHUB_APP_SLUG"),
        private_key=_private_key(),
        webhook_secret=_env("GITHUB_APP_WEBHOOK_SECRET"),
    )


def is_configured() -> bool:
    return get_github_app_config().configured


def install_url(slug: Optional[str] = None) -> Optional[str]:
    config = get_github_app_config()
    slug = slug or config.slug
    if not slug:
        return None
    return f"https://github.com/apps/{quote(slug, safe='')}/installations/new"


def build_app_jwt(app_id: str, private_key: str, *, now: Optional[int] = None,
                  ttl_seconds: int = 540) -> str:
    """Build a short-lived RS256 GitHub App JWT (max 10 minutes)."""
    if not app_id or not private_key:
        raise ValueError("GitHub App id and private key are required")
    issued_at = int(now if now is not None else time.time())
    payload = {
        "iat": issued_at - 60,
        "exp": issued_at + min(max(int(ttl_seconds), 1), 540),
        "iss": str(app_id),
    }
    return jwt.encode(payload, private_key, algorithm="RS256")


class GitHubAppClient:
    """Minimal async client for installation tokens and check runs."""

    def __init__(self, config: Optional[GitHubAppConfig] = None,
                 *, api_url: str = GITHUB_API_URL,
                 client: Optional[httpx.AsyncClient] = None):
        self.config = config or get_github_app_config()
        self.api_url = api_url.rstrip("/")
        self._external_client = client

    def _app_jwt(self) -> str:
        return build_app_jwt(self.config.app_id, self.config.private_key)

    def _headers(self, token: str) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def installation_token(self, installation_id: int | str) -> str:
        if not self.config.configured:
            raise RuntimeError("GitHub App is not configured")
        raw_id = str(installation_id) if isinstance(installation_id, int) and not isinstance(installation_id, bool) else installation_id
        if not isinstance(raw_id, str) or not _INSTALLATION_RE.fullmatch(raw_id):
            raise ValueError("installation_id must be numeric")
        url = f"{self.api_url}/app/installations/{raw_id}/access_tokens"
        client = self._external_client or httpx.AsyncClient(timeout=15)
        try:
            response = await client.post(url, headers=self._headers(self._app_jwt()))
            response.raise_for_status()
            data = response.json()
            token = data.get("token") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token:
                raise RuntimeError("GitHub App token response missing token")
            return token
        finally:
            if self._external_client is None:
                await client.aclose()

    async def create_check_run(self, repo: str, head_sha: str, *,
                               name: str, summary: str,
                               conclusion: Optional[str] = None,
                               details_url: Optional[str] = None,
                               installation_id: Optional[int | str] = None,
                               token: Optional[str] = None) -> Dict[str, Any]:
        if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
            raise ValueError("repo must be owner/name")
        repo_name = repo.split("/", 1)[1]
        if repo_name in {".", ".."}:
            raise ValueError("repo must be owner/name")
        if not isinstance(head_sha, str) or not _SHA_RE.fullmatch(head_sha):
            raise ValueError("head_sha must be a 40-character commit SHA")
        if conclusion is not None:
            if not isinstance(conclusion, str) or conclusion not in _CONCLUSIONS:
                raise ValueError("Invalid check-run conclusion")
        if token is None:
            if installation_id is None:
                raise ValueError("installation_id or token is required")
            token = await self.installation_token(installation_id)
        payload: Dict[str, Any] = {
            "name": name[:100],
            "head_sha": head_sha,
            "status": "completed" if conclusion else "in_progress",
            "output": {
                "title": name[:255],
                "summary": summary[:65000],
            },
        }
        if conclusion:
            payload["conclusion"] = conclusion
        if details_url:
            payload["details_url"] = details_url
        url = f"{self.api_url}/repos/{repo}/check-runs"
        client = self._external_client or httpx.AsyncClient(timeout=15)
        try:
            response = await client.post(
                url, headers=self._headers(token), json=payload)
            response.raise_for_status()
            return response.json()
        finally:
            if self._external_client is None:
                await client.aclose()


async def publish_check_run(repo: str, head_sha: str, *, name: str,
                            summary: str, conclusion: Optional[str] = None,
                            details_url: Optional[str] = None,
                            installation_id: Optional[int | str] = None,
                            token: Optional[str] = None,
                            client: Optional[GitHubAppClient] = None) -> Dict[str, Any]:
    checker = client or GitHubAppClient()
    return await checker.create_check_run(
        repo, head_sha, name=name, summary=summary, conclusion=conclusion,
        details_url=details_url, installation_id=installation_id, token=token)
