"""
Notification demo on port 9003. Set AUTOCURE_ENABLED=1 to stream as notification-svc.
Set AUTOCURE_INJECT_ERRORS=1 to simulate background failures and delivery timeouts.
"""

import random
from datetime import datetime, timezone
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query
import uvicorn

if __package__:
    from .autocure_client import demo_lifespan, service_health, service_logger
else:
    from autocure_client import demo_lifespan, service_health, service_logger

logger = service_logger('notification')

# ─── In-memory data ───────────────────────────────────────────────

templates = {
    "welcome": "Welcome to {app}, {name}!",
    "password_reset": "Reset your password: {link}",
    "order_confirm": "Order #{order_id} confirmed. Total: ${total}",
    # "invoice" deliberately missing
}

notification_log: list[dict] = []
notif_counter = 0


# ─── Error-injection helpers ──────────────────────────────────────

def _maybe_smtp_failure():
    """ConnectionRefusedError - SMTP server down."""
    if random.random() < 0.5:
        raise ConnectionRefusedError(
            "[Errno 111] SMTP connection refused: mail.internal.local:587"
        )
    return True


def _maybe_template_missing():
    """KeyError - missing notification template."""
    tpl_name = random.choice(["welcome", "order_confirm", "invoice", "password_reset"])
    body = templates[tpl_name]  # KeyError on "invoice"
    return body


def _maybe_bad_email():
    """ValueError - invalid email address."""
    addr = random.choice(["user@example.com", "not-an-email", "admin@corp.io"])
    if "@" not in addr:
        raise ValueError(f"Invalid email address: '{addr}'")
    return addr


def _maybe_webhook_timeout():
    """TimeoutError - webhook delivery."""
    if random.random() < 0.5:
        raise TimeoutError(
            "Webhook delivery to https://hooks.slack.com/T012/B345 timed out after 10s"
        )
    return True


ERROR_FUNCS = [_maybe_smtp_failure, _maybe_template_missing, _maybe_bad_email, _maybe_webhook_timeout]


app = FastAPI(title='Notification Service', version='1.0.0',
              lifespan=demo_lifespan(logger, ERROR_FUNCS, (15, 20)))


@app.get("/health")
async def health():
    return service_health(app, 'notification')


@app.post("/api/notifications/email")
async def send_email(body: dict):
    global notif_counter
    to = body.get("to", "")
    template = body.get("template", "welcome")
    params = body.get("params", {})

    logger.info(f"Sending email: to={to}, template={template}")

    if not isinstance(to, str) or to.count('@') != 1 or not all(to.split('@')) or any(c.isspace() for c in to):
        logger.warning(
            f"Invalid email address: '{to}'",
            extra={"api_endpoint": "/api/notifications/email", "http_method": "POST"},
        )
        raise HTTPException(status_code=400, detail="Invalid email address")

    if not isinstance(template, str) or not isinstance(params, dict):
        raise HTTPException(status_code=400, detail='Expected a template name and a params object')
    if template not in templates:
        logger.warning(
            f"Template '{template}' not found",
            extra={"api_endpoint": "/api/notifications/email", "http_method": "POST"},
        )
        raise HTTPException(status_code=404, detail=f"Template '{template}' not found")

    try:
        body_text = templates[template].format(**params)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f'Missing template parameter {exc.args[0]}') from exc
    notif_counter += 1
    record = {
        "id": notif_counter,
        "type": "email",
        "to": to,
        "body": body_text,
        "status": "sent",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    notification_log.append(record)
    logger.info(f"Email #{notif_counter} sent to {to}")
    return record


@app.post("/api/notifications/webhook")
async def send_webhook(body: dict):
    global notif_counter
    url = body.get("url", "")

    logger.info(f"Sending webhook to {url}")

    try:
        parsed = urlsplit(url if isinstance(url, str) else '')
        valid = (parsed.scheme in ('http', 'https') and parsed.hostname and parsed.port != 0
                 and not any(c.isspace() for c in url))
    except ValueError:
        valid = False
    if not valid:
        logger.warning(
            f"Invalid webhook URL: '{url}'",
            extra={"api_endpoint": "/api/notifications/webhook", "http_method": "POST"},
        )
        raise HTTPException(status_code=400, detail="Invalid URL")

    # Simulate occasional timeout
    if getattr(app.state, 'inject_errors', False) and random.random() < 0.15:
        logger.error(
            f"Webhook delivery to {url} timed out after 10s",
            exc_info=False,
            extra={"api_endpoint": "/api/notifications/webhook", "http_method": "POST"},
        )
        raise HTTPException(status_code=504, detail="Webhook delivery timeout")

    notif_counter += 1
    record = {
        "id": notif_counter,
        "type": "webhook",
        "url": url,
        "status": "delivered",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    notification_log.append(record)
    logger.info(f"Webhook #{notif_counter} delivered to {url}")
    return record


@app.get("/api/notifications")
async def list_notifications(limit: int = Query(20, ge=1)):
    logger.info("Listing recent notifications")
    return {"notifications": notification_log[-limit:]}


@app.get("/api/templates")
async def list_templates():
    return {"templates": list(templates.keys())}


# ─── Entry point ──────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9003)
