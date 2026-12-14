"""
Analytics demo on port 9004. Set AUTOCURE_ENABLED=1 to stream as analytics-svc.
Set AUTOCURE_INJECT_ERRORS=1 to simulate failures in background checks.
"""

import csv
import io
import json
import random
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Query
import uvicorn

if __package__:
    from .autocure_client import demo_lifespan, service_health, service_logger
else:
    from autocure_client import demo_lifespan, service_health, service_logger

logger = service_logger('analytics')

# ─── In-memory data ───────────────────────────────────────────────

events: list[dict] = []
metrics: dict = {
    "page_views": {"count": 0, "last_value": None},
    "signups": {"count": 0, "last_value": None},
    "api_calls": {"count": 0, "last_value": None},
}

COUNTER_LIMIT = 999_999
event_counter = 0


# ─── Error-injection helpers ──────────────────────────────────────

def _maybe_div_zero():
    """ZeroDivisionError computing average on empty dataset."""
    empty_dataset: list[float] = []
    avg = sum(empty_dataset) / len(empty_dataset)  # ZeroDivisionError
    return avg


def _maybe_type_error():
    metric = None
    return metric["count"]  # TypeError: 'NoneType' is not subscriptable


def _maybe_overflow():
    """OverflowError when counter exceeds limit."""
    val = COUNTER_LIMIT + random.randint(1, 100)
    if val > COUNTER_LIMIT:
        raise OverflowError(
            f"Metric counter overflow: {val} exceeds limit {COUNTER_LIMIT}"
        )
    return val


def _maybe_file_not_found():
    """FileNotFoundError reading missing export."""
    raise FileNotFoundError('Simulated missing export')


ERROR_FUNCS = [_maybe_div_zero, _maybe_type_error, _maybe_overflow, _maybe_file_not_found]


app = FastAPI(title='Analytics Service', version='1.0.0',
              lifespan=demo_lifespan(logger, ERROR_FUNCS, (55, 110)))


@app.get("/health")
async def health():
    return service_health(app, 'analytics')


@app.post("/api/events")
async def track_event(body: dict):
    global event_counter
    event_type = body.get("event", "page_view")
    user_id = body.get("user_id", "anonymous")
    properties = body.get("properties", {})
    if not isinstance(event_type, str) or not event_type.strip() or not isinstance(properties, dict):
        raise HTTPException(status_code=400, detail='Expected an event name and a properties object')
    if type(user_id) not in (str, int) or not str(user_id).strip():
        raise HTTPException(status_code=400, detail='Expected a nonempty user ID')

    logger.info(f"Tracking event: {event_type} by {user_id}")

    event_counter += 1
    record = {
        "id": event_counter,
        "event": event_type,
        "user_id": user_id,
        "properties": properties,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    events.append(record)

    # Update metric counters
    key = '_'.join(event_type.lower().split())
    key = {'page_view': 'page_views', 'signup': 'signups', 'api_call': 'api_calls'}.get(key, key)
    metric = metrics.setdefault(key, {'count': 0, 'last_value': None})
    metric['count'] += 1
    metric['last_value'] = record['timestamp']

    return record


@app.get("/api/events")
async def list_events(limit: int = Query(50, ge=1)):
    logger.info(f"Listing last {limit} events")
    return {"events": events[-limit:], "total": len(events)}


@app.get("/api/metrics")
async def get_metrics():
    logger.info("Fetching all metrics")
    return {"metrics": metrics, "total_events": len(events)}


@app.get("/api/metrics/{key}")
async def get_metric(key: str):
    logger.info(f"Fetching metric: {key}")
    if key not in metrics:
        logger.warning(
            f"Metric '{key}' not found - available: {list(metrics.keys())}",
            extra={"api_endpoint": f"/api/metrics/{key}", "http_method": "GET"},
        )
        raise HTTPException(status_code=404, detail=f"Metric '{key}' not found")
    return {key: metrics[key]}


@app.get("/api/analytics/summary")
async def analytics_summary():
    if not events:
        return {'total_events': 0, 'avg_per_hour': 0}
    first = datetime.fromisoformat(events[0]['timestamp'])
    hours = (datetime.now(timezone.utc) - first).total_seconds() / 3600
    return {'total_events': len(events), 'avg_per_hour': round(len(events) / hours, 2) if hours > 0 else 0}


@app.get("/api/export")
async def export_data(format: str = "json"):
    logger.info(f"Exporting analytics data as {format}")
    if format == "json":
        return {"events": events, "metrics": metrics}
    elif format == "csv":
        output = io.StringIO(newline='')
        writer = csv.DictWriter(output, fieldnames=['id', 'event', 'user_id', 'properties', 'timestamp'])
        writer.writeheader()
        for event in events:
            writer.writerow(dict(event, properties=json.dumps(event['properties'])))
        return {'csv': output.getvalue()}
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported format: {format}")


# ─── Entry point ──────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9004)
