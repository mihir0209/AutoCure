"""Outbound incident notifications for Slack/Teams/PagerDuty/generic webhooks."""

from __future__ import annotations

import asyncio
import concurrent.futures
import html
import os
from typing import Any, Dict, List, Optional

import httpx

from utils.logger import setup_colored_logger

logger = setup_colored_logger("notifications")

_TIMEOUT_SECONDS = 5.0
_tasks: set[asyncio.Task] = set()


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def configured_targets() -> Dict[str, str]:
    targets: Dict[str, str] = {}
    if _env("AUTOCURE_SLACK_WEBHOOK_URL"):
        targets["slack"] = _env("AUTOCURE_SLACK_WEBHOOK_URL")
    if _env("AUTOCURE_TEAMS_WEBHOOK_URL"):
        targets["teams"] = _env("AUTOCURE_TEAMS_WEBHOOK_URL")
    if _env("AUTOCURE_PAGERDUTY_ROUTING_KEY"):
        targets["pagerduty"] = (_env("AUTOCURE_PAGERDUTY_EVENTS_URL")
                                or "https://events.pagerduty.com/v2/enqueue")
    if _env("AUTOCURE_GENERIC_WEBHOOK_URL"):
        targets["generic"] = _env("AUTOCURE_GENERIC_WEBHOOK_URL")
    return targets


def _incident_fields(incident: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": incident.get("id"),
        "service_id": incident.get("service_id"),
        "title": incident.get("title"),
        "severity": incident.get("severity"),
        "status": incident.get("status"),
        "occurrence_count": incident.get("occurrence_count"),
        "first_seen": incident.get("first_seen"),
        "last_seen": incident.get("last_seen"),
        "environment": incident.get("environment", ""),
        "release": incident.get("release", ""),
        "commit_sha": incident.get("commit_sha", ""),
    }


def _slack_escape(value: Any) -> str:
    return (str(value if value is not None else "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _html_escape(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def build_payload(provider: str, incident: Dict[str, Any], *,
                  event: str = "incident.created") -> Dict[str, Any]:
    fields = _incident_fields(incident)
    summary = (f"[{fields['severity']}] {fields['service_id']}: "
               f"{fields['title']} (x{fields['occurrence_count']})")
    if provider == "slack":
        safe_summary = _slack_escape(summary)
        return {
            "text": safe_summary,
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*{safe_summary}*"}},
                {"type": "context", "elements": [{
                    "type": "mrkdwn",
                    "text": (f"Incident `{_slack_escape(fields['id'])}` | "
                             f"status `{_slack_escape(fields['status'])}` | "
                             f"env `{_slack_escape(fields['environment'] or '-')}` | "
                             f"release `{_slack_escape(fields['release'] or '-')}`"),
                }]},
            ],
        }
    if provider == "teams":
        safe_summary = _html_escape(summary)
        facts = [{"name": key, "value": _html_escape(value)}
                 for key, value in fields.items()]
        return {
            "@type": "MessageCard",
            "@context": "http://schema.org/extensions",
            "summary": safe_summary,
            "themeColor": "D93025" if fields["severity"] in {"high", "critical"} else "F29900",
            "title": safe_summary,
            "sections": [{"facts": facts}],
        }
    if provider == "pagerduty":
        event_action = (
            "resolve" if "resolved" in event
            else "acknowledge" if event in (
                "incident.acknowledged", "incident.muted")
            else "trigger"
        )
        return {
            "routing_key": _env("AUTOCURE_PAGERDUTY_ROUTING_KEY"),
            "event_action": event_action,
            "dedup_key": fields["id"],
            "payload": {
                "summary": summary[:1024],
                "source": fields["service_id"] or "autocure",
                "severity": {
                    "critical": "critical",
                    "high": "error",
                    "medium": "warning",
                    "low": "info",
                }.get(fields["severity"], "warning"),
                "custom_details": fields,
            },
        }
    return {
        "event": event,
        "incident": fields,
    }


async def _post_json(client: httpx.AsyncClient, url: str,
                     payload: Dict[str, Any]) -> bool:
    response = await client.post(url, json=payload)
    if response.status_code < 200 or response.status_code >= 300:
        logger.warning("Notification delivery failed: status=%s", response.status_code)
        return False
    return True


async def dispatch_incident_notifications(
        incident: Dict[str, Any], *, event: str = "incident.created",
        client: Optional[httpx.AsyncClient] = None) -> List[Dict[str, Any]]:
    targets = configured_targets()
    if not targets:
        return []
    results: List[Dict[str, Any]] = []
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=_TIMEOUT_SECONDS)
    try:
        for provider, url in targets.items():
            payload = build_payload(provider, incident, event=event)
            try:
                ok = await _post_json(client, url, payload)
            except Exception as exc:
                logger.warning("Notification delivery failed: %s", type(exc).__name__)
                ok = False
            results.append({"provider": provider, "ok": ok})
    finally:
        if own_client:
            await client.aclose()
    return results


def dispatch_incident_notifications_sync(
        incident: Dict[str, Any], *, event: str = "incident.created",
) -> List[Dict[str, Any]]:
    """Deliver notifications from synchronous code such as the MCP stdio server."""
    targets = configured_targets()
    if not targets:
        return []
    timeout = _TIMEOUT_SECONDS * len(targets) + 2.0

    async def _dispatch():
        return await asyncio.wait_for(
            dispatch_incident_notifications(incident, event=event),
            timeout=timeout,
        )

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_dispatch())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(_dispatch())).result(
            timeout=timeout + 2.0)


def schedule_incident_notification(incident: Dict[str, Any], *,
                                   event: str = "incident.created") -> Optional[asyncio.Task]:
    if not configured_targets():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = loop.create_task(dispatch_incident_notifications(incident, event=event))
    _tasks.add(task)

    def _done(done_task):
        _tasks.discard(done_task)
        if not done_task.cancelled():
            exc = done_task.exception()
            if exc is not None:
                logger.warning("Notification task failed: %s", type(exc).__name__)

    task.add_done_callback(_done)
    return task
