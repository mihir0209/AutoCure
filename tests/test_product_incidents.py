"""Tests for incident grouping/lifecycle, OTLP ingestion, and observability APIs."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from database.incident_store import (
    IncidentStore, close_incident_store, get_incident_store,
    reset_incident_store_for_tests,
)
from services.incidents import (
    fingerprint_log, normalize_message, record_log_incident, severity_for_log,
)
from services.otlp import decode_otlp_logs, decode_otlp_traces
from utils.models import LogEntry


@pytest.fixture
def isolated_incidents(tmp_path):
    reset_incident_store_for_tests(tmp_path / "incidents.db")
    yield get_incident_store()
    close_incident_store()


def _entry(message="ValueError: boom 123", level="ERROR", **extra):
    data = {"level": level, "message": message, "user_id": "svc", **extra}
    return LogEntry.model_validate(data)


def test_incident_fingerprint_groups_variable_ids_and_updates_lifecycle(
        isolated_incidents):
    store = isolated_incidents
    first = record_log_incident(
        "svc-a", _entry("ValueError: bad id 12345"),
        environment="staging", release="1.2.3", commit_sha="abc123",
        notify=False,
    )
    second = record_log_incident(
        "svc-a", _entry("ValueError: bad id 98765"),
        environment="staging", release="1.2.4", notify=False,
    )
    assert first["id"] == second["id"]
    assert first["status"] == "new"
    assert second["occurrence_count"] == 2
    assert second["release"] == "1.2.4"
    assert len(second["sample_logs"]) == 2
    assert second["last_log"]["message"] == "ValueError: bad id 98765"
    assert store.count() == 1

    resolved = store.update_incident(
        first["id"], status="resolved", assignee="alice", metadata={"ticket": "ABC-1"})
    assert resolved["status"] == "resolved"
    assert resolved["assignee"] == "alice"
    assert resolved["resolved_at"]
    assert resolved["metadata"]["ticket"] == "ABC-1"

    reopened = record_log_incident("svc-a", _entry("ValueError: bad id 333"), notify=False)
    assert reopened["id"] == first["id"]
    assert reopened["status"] == "open"
    assert reopened["occurrence_count"] == 3
    assert reopened["resolved_at"] is None

    escalated = record_log_incident("svc-a", _entry("ValueError: bad id 1", level="FATAL"),
                                    notify=False)
    assert escalated["severity"] == "critical"
    listed = store.list_incidents(service_id="svc-a", status="open")
    assert listed["total"] == 1 and listed["incidents"][0]["id"] == first["id"]

    with pytest.raises(ValueError):
        store.update_incident(first["id"], status="not-a-status")
    with pytest.raises(ValueError):
        store.update_incident(first["id"], severity="unknown")
    assert store.get_incident("missing") is None
    assert store.delete_for_service("svc-a") == 1
    assert store.count() == 0


def test_fingerprint_and_message_normalization_are_stable():
    a = _entry("TimeoutError: request abcdef123456 failed for id "
               "11111111-2222-3333-4444-555555555555 at 2026-12-30T01:02:03Z")
    b = _entry("TimeoutError: request 999999999999 failed for id "
               "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee at 2026-12-30T04:05:06Z")
    assert normalize_message(a.message) == normalize_message(b.message)
    assert fingerprint_log("svc", a) == fingerprint_log("svc", b)
    assert fingerprint_log("svc", a) != fingerprint_log("other", b)
    assert severity_for_log("ERROR") == "high"
    assert severity_for_log("CRITICAL") == "critical"
    assert severity_for_log("WARNING") == "medium"
    assert record_log_incident("svc", _entry("INFO", level="INFO"), notify=False) is None


def test_incident_redacts_secrets_in_payloads_and_metadata(isolated_incidents):
    incident = record_log_incident(
        "secret-svc",
        _entry(
            "ValueError: auth failed Authorization: Bearer syntheticBearer123 "
            "api_key=syntheticApiKey456",
            metadata={
                "authorization": "Bearer syntheticMetadataToken",
                "api_key": "synthetic-metadata-key",
                "password": "synthetic-password",
                "safe": "visible-value",
            },
        ),
        metadata={
            "token": "synthetic-top-token",
            "nested": {"secret": "synthetic-nested-secret"},
            "ok": 1,
        },
        notify=False,
    )
    assert incident is not None
    serialized = json.dumps(incident)
    for secret in (
        "syntheticBearer123", "syntheticApiKey456",
        "syntheticMetadataToken", "synthetic-metadata-key",
        "synthetic-password", "synthetic-top-token",
        "synthetic-nested-secret",
    ):
        assert secret not in serialized
    assert "[REDACTED]" in serialized
    assert incident["metadata"]["ok"] == 1
    assert incident["last_log"]["metadata"]["safe"] == "visible-value"


def test_incident_patch_metadata_and_otlp_resources_are_redacted(
        offline_server, isolated_incidents, monkeypatch):
    import main
    import api.ingestion as ingestion

    async def no_queue(*args, **kwargs):
        return False

    monkeypatch.setattr(ingestion, "_queue_analysis_if_error", no_queue)
    incident = record_log_incident(
        "patch-redact-svc", _entry("ValueError: patch redact 11"), notify=False)
    payload = _otlp_log_payload(
        message="ValueError: otlp redact 22", service="otlp-redact-svc")
    payload["resourceLogs"][0]["resource"]["attributes"] = [
        {"key": "service.name", "value": {"stringValue": "otlp-redact-svc"}},
        {"key": "deployment.environment.name",
         "value": {"stringValue": "password=synthetic-env-pass"}},
        {"key": "service.version",
         "value": {"stringValue": "token=synthetic-release-token"}},
        {"key": "vcs.ref.head.revision",
         "value": {"stringValue": "api_key=synthetic-commit-key"}},
    ]

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            patched = await http.patch(
                f"/api/v1/incidents/{incident['id']}",
                json={"metadata": {
                    "password": "synthetic-patch-password",
                    "token": "synthetic-patch-token",
                    "api_key": "synthetic-patch-key",
                    "nested": {"secret": "synthetic-patch-nested"},
                    "ok": 1,
                }})
            assert patched.status_code == 200
            body = patched.json()
            text = json.dumps(body)
            for secret in (
                "synthetic-patch-password", "synthetic-patch-token",
                "synthetic-patch-key", "synthetic-patch-nested",
            ):
                assert secret not in text
            assert body["metadata"]["ok"] == 1
            assert "[REDACTED]" in text
            otlp = await http.post("/v1/logs", json=payload)
            assert otlp.status_code == 200

    asyncio.run(exercise())
    stored = get_incident_store().list_incidents(
        service_id="otlp-redact-svc")["incidents"]
    assert len(stored) == 1
    stored_text = json.dumps(stored[0])
    for secret in (
        "synthetic-env-pass", "synthetic-release-token",
        "synthetic-commit-key",
    ):
        assert secret not in stored_text


def test_incident_reopen_schedules_reopened_notification(
        isolated_incidents, monkeypatch):
    import services.incidents as incident_service

    scheduled = []

    def capture(incident, *, event="incident.created"):
        scheduled.append((incident["id"], event))

    monkeypatch.setattr(incident_service, "schedule_incident_notification",
                        capture)
    incident = record_log_incident(
        "reopen-svc", _entry("ValueError: reopen 33"), notify=False)
    store = get_incident_store()
    store.update_incident(incident["id"], status="resolved")
    reopened = record_log_incident(
        "reopen-svc", _entry("ValueError: reopen 33"), notify=True)
    assert reopened["status"] == "open"
    assert reopened["occurrence_count"] == 2
    assert scheduled == [(incident["id"], "incident.reopened")]


def test_otlp_reopen_with_secret_bearing_message_queues_analysis(
        offline_server, isolated_incidents, monkeypatch):
    import main
    import api.ingestion as ingestion

    queued = []

    async def capture_queue(*args, **kwargs):
        queued.append(args)
        return False

    monkeypatch.setattr(ingestion, "_queue_analysis_if_error", capture_queue)
    message = "ValueError: auth failed Authorization: Bearer syntheticToken12345"
    payload = _otlp_log_payload(message=message, service="otlp-reopen-svc")
    records, errors = decode_otlp_logs(payload)
    assert errors == [] and len(records) == 1
    incident = record_log_incident(
        "otlp-reopen-svc", records[0]["log_entry"], notify=False)
    store = get_incident_store()
    store.update_incident(incident["id"], status="resolved")

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            response = await http.post("/v1/logs", json=payload)
            assert response.status_code == 200

    asyncio.run(exercise())
    stored = store.get_incident(incident["id"])
    assert stored["status"] == "open"
    assert stored["occurrence_count"] == 2
    assert len(queued) == 1


def test_incident_rest_api_list_get_patch(offline_server, isolated_incidents):
    import main

    first = record_log_incident(
        "h11-route-svc", _entry("KeyError: missing", level="ERROR"),
        notify=False)
    record_log_incident("h11-route-svc", _entry("KeyError: missing", level="ERROR"),
                        notify=False)

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            listed = await http.get("/api/v1/incidents",
                                    params={"service_id": "h11-route-svc"})
            assert listed.status_code == 200
            payload = listed.json()
            assert payload["total"] == 1
            assert payload["incidents"][0]["occurrence_count"] == 2
            detail = await http.get(f"/api/v1/incidents/{first['id']}")
            assert detail.status_code == 200 and detail.json()["id"] == first["id"]
            patched = await http.patch(
                f"/api/v1/incidents/{first['id']}",
                json={"status": "acknowledged", "assignee": "bob",
                      "severity": "medium", "metadata": {"area": "api"}})
            assert patched.status_code == 200
            body = patched.json()
            assert body["status"] == "acknowledged" and body["assignee"] == "bob"
            assert body["severity"] == "medium" and body["metadata"] == {"area": "api"}
            cleared = await http.patch(f"/api/v1/incidents/{first['id']}",
                                       json={"assignee": ""})
            assert cleared.status_code == 200 and cleared.json()["assignee"] is None
            bad = await http.patch(f"/api/v1/incidents/{first['id']}",
                                   json={"status": "bogus"})
            assert bad.status_code == 400
            missing = await http.get("/api/v1/incidents/does-not-exist")
            assert missing.status_code == 404
            assert (await http.get("/api/v1/incidents/not-an-id")).status_code == 404

    import asyncio
    asyncio.run(exercise())


def test_incident_metrics_count_created_and_updated(isolated_incidents):
    import observability
    observability.metrics.clear()
    record_log_incident("metrics-svc", _entry("ValueError: one"), notify=False)
    record_log_incident("metrics-svc", _entry("ValueError: one"), notify=False)
    assert observability.metrics.counter_value(
        "autocure_incidents_total", {"event": "created", "severity": "high"}) == 1
    assert observability.metrics.counter_value(
        "autocure_incidents_total", {"event": "updated", "severity": "high"}) == 1


def test_real_service_token_verification_matches_service_id(
        offline_server, tmp_path, monkeypatch):
    import main
    from auth import AuthManager

    manager = AuthManager(tmp_path / "auth.db", profile="trusted-local")
    token, _ = manager.rotate_service_token("real-token-svc", "admin")
    monkeypatch.setattr(main, "_auth", manager)
    monkeypatch.setattr(main, "PROFILE", "production")
    main.user_registrations["real-token-svc"] = SimpleNamespace()
    try:
        assert main._production_service_token_auth(token, "real-token-svc") is not None
        assert main._production_service_token_auth(token, "other-svc") is None
        assert main._production_service_token_auth("acs_wrong", "real-token-svc") is None
    finally:
        main.user_registrations.pop("real-token-svc", None)


def test_incident_rest_api_filters_invalid_query_values(offline_server, isolated_incidents):
    import main
    import asyncio

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            assert (await http.get("/api/v1/incidents?status=bad")).status_code == 400
            assert (await http.get("/api/v1/incidents?severity=bad")).status_code == 400

    asyncio.run(exercise())


def test_incident_patch_schedules_lifecycle_notifications(
        offline_server, isolated_incidents, monkeypatch):
    import main
    import services.incidents as incident_service

    scheduled = []

    def capture(incident, *, event="incident.created"):
        scheduled.append((incident["id"], event))

    monkeypatch.setattr(incident_service, "schedule_incident_notification",
                        capture)
    incident = record_log_incident(
        "notify-lifecycle-svc", _entry("ValueError: lifecycle 42"), notify=False)

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            path = f"/api/v1/incidents/{incident['id']}"
            assert (await http.patch(path, json={"status": "acknowledged"})).status_code == 200
            assert (await http.patch(path, json={"status": "resolved"})).status_code == 200
            assert (await http.patch(path, json={"status": "open"})).status_code == 200
            assert (await http.patch(path, json={"status": "open"})).status_code == 200
            assert (await http.patch(path, json={"assignee": "alice"})).status_code == 200
            assert (await http.patch(path, json={"status": "muted"})).status_code == 200

    asyncio.run(exercise())
    assert scheduled == [
        (incident["id"], "incident.acknowledged"),
        (incident["id"], "incident.resolved"),
        (incident["id"], "incident.reopened"),
        (incident["id"], "incident.muted"),
    ]


def test_incident_visibility_authorization_for_non_admin(
        offline_server, isolated_incidents, monkeypatch):
    import main
    import api.incidents as incident_routes
    from fastapi import HTTPException

    visible = record_log_incident(
        "visible-svc", _entry("ValueError: visible 101"), notify=False)
    hidden = record_log_incident(
        "hidden-svc", _entry("ValueError: hidden 202"), notify=False)
    viewer = SimpleNamespace(id=2, username="viewer", role="viewer", disabled=False)
    monkeypatch.setattr(main, "PROFILE", "production")
    monkeypatch.setattr(main._auth, "get_session",
                        lambda token: viewer if token == "viewer-session" else None)
    monkeypatch.setattr(main, "_visible_user_ids",
                        lambda user: {"visible-svc"})
    cookies = {"session_token": "viewer-session", "csrf_token": "csrf-token"}
    headers = {"X-CSRF-Token": "csrf-token"}

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            assert (await http.get("/api/v1/incidents")).status_code == 401
            listed = await http.get("/api/v1/incidents", cookies=cookies)
            assert listed.status_code == 200
            payload = listed.json()
            assert payload["total"] == 1
            assert payload["incidents"][0]["id"] == visible["id"]
            hidden_list = await http.get(
                "/api/v1/incidents", params={"service_id": "hidden-svc"},
                cookies=cookies)
            assert hidden_list.status_code == 200
            assert hidden_list.json()["total"] == 0
            assert (await http.get(
                f"/api/v1/incidents/{visible['id']}",
                cookies=cookies)).status_code == 200
            assert (await http.get(
                f"/api/v1/incidents/{hidden['id']}",
                cookies=cookies)).status_code == 404
            visible_patch = await http.patch(
                f"/api/v1/incidents/{visible['id']}",
                json={"status": "acknowledged"}, cookies=cookies,
                headers=headers)
            assert visible_patch.status_code == 403
            hidden_patch = await http.patch(
                f"/api/v1/incidents/{hidden['id']}",
                json={"status": "resolved"}, cookies=cookies,
                headers=headers)
            assert hidden_patch.status_code == 403

    asyncio.run(exercise())
    request = SimpleNamespace(state=SimpleNamespace(user=viewer), cookies={})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(incident_routes.update_incident(
            hidden["id"], incident_routes.IncidentPatch(status="resolved"),
            request))
    assert exc.value.status_code == 404
    assert get_incident_store().get_incident(hidden["id"])["status"] != "resolved"


def test_otlp_nonfinite_doubles_and_incident_metadata_are_json_safe(
        offline_server, isolated_incidents):
    import main

    payload = _otlp_log_payload(message="ValueError: finite check 7")
    payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["attributes"].extend([
        {"key": "metric.nan", "value": {"doubleValue": "NaN"}},
        {"key": "metric.inf", "value": {"doubleValue": "Infinity"}},
        {"key": "metric.raw_nan", "value": float("nan")},
        {"key": "metric.raw_inf", "value": float("inf")},
        {"key": "metric.finite", "value": {"doubleValue": "1.5"}},
    ])
    records, errors = decode_otlp_logs(payload)
    assert errors == []
    attributes = records[0]["log_entry"].metadata["otlp_attributes"]
    assert attributes["metric.nan"] is None
    assert attributes["metric.inf"] is None
    assert attributes["metric.raw_nan"] is None
    assert attributes["metric.raw_inf"] is None
    assert attributes["metric.finite"] == 1.5
    incident = record_log_incident(
        "finite-svc", _entry("ValueError: finite check 7"), notify=False)

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            patched = await http.patch(
                f"/api/v1/incidents/{incident['id']}",
                content='{"metadata": {"latency": NaN, "ok": 1}}',
                headers={"content-type": "application/json"})
            assert patched.status_code == 200
            assert "NaN" not in patched.text
            metadata = patched.json()["metadata"]
            assert metadata["latency"] is None and metadata["ok"] == 1

    asyncio.run(exercise())


def _otlp_log_payload(message="ValueError: exploded 42", service="otlp-svc"):
    return {
        "resourceLogs": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": service}},
                {"key": "deployment.environment.name", "value": {"stringValue": "prod"}},
                {"key": "service.version", "value": {"stringValue": "2.1.0"}},
                {"key": "vcs.ref.head.revision", "value": {"stringValue": "deadbeef"}},
            ]},
            "scopeLogs": [{
                "scope": {"name": "test-scope"},
                "logRecords": [{
                    "timeUnixNano": "1767225600000000000",
                    "severityText": "ERROR",
                    "severityNumber": 17,
                    "body": {"stringValue": message},
                    "traceId": "a" * 32,
                    "spanId": "b" * 16,
                    "attributes": [
                        {"key": "exception.type", "value": {"stringValue": "ValueError"}},
                        {"key": "exception.stacktrace", "value": {"stringValue": "Traceback..."}},
                        {"key": "code.filepath", "value": {"stringValue": "app.py"}},
                        {"key": "code.lineno", "value": {"intValue": "42"}},
                    ],
                }],
            }],
        }],
    }


def test_otlp_logs_and_traces_decode_to_log_entries():
    records, errors = decode_otlp_logs(_otlp_log_payload())
    assert errors == []
    record = records[0]
    assert record["service_id"] == "otlp-svc"
    assert record["environment"] == "prod" and record["release"] == "2.1.0"
    assert record["commit_sha"] == "deadbeef" and record["trace_id"] == "a" * 32
    entry = record["log_entry"]
    assert entry.level == "ERROR" and entry.user_id == "otlp-svc"
    assert entry.source_file == "app.py" and entry.line_number == 42
    assert "ValueError: exploded 42" in entry.message
    assert entry.stack_trace == "Traceback..."
    assert entry.metadata["otlp_attributes"]["exception.type"] == "ValueError"

    bad_payload = {"resourceLogs": [{"resource": {"attributes": []},
                                     "scopeLogs": [{"logRecords": [{"body": {"stringValue": "x"}}]}]}]}
    records, errors = decode_otlp_logs(bad_payload)
    assert records == [] and "missing or invalid service.name" in errors
    with pytest.raises(ValueError):
        decode_otlp_logs([])

    trace_payload = {
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "otlp-svc"}},
            ]},
            "scopeSpans": [{"scope": {"name": "s"}, "spans": [
                {"traceId": "c" * 32, "spanId": "d" * 16, "name": "GET /x",
                 "status": {"code": 2},
                 "events": [{"name": "exception", "attributes": [
                     {"key": "exception.type", "value": {"stringValue": "RuntimeError"}},
                     {"key": "exception.message", "value": {"stringValue": "trace boom"}},
                 ]}],
                 "attributes": [
                     {"key": "code.filepath", "value": {"stringValue": "handler.py"}},
                     {"key": "code.lineno", "value": {"intValue": 7}},
                 ]},
                {"traceId": "e" * 32, "spanId": "f" * 16, "name": "ok",
                 "status": {"code": 0}},
            ]}],
        }],
    }
    records, errors = decode_otlp_traces(trace_payload)
    assert errors == [] and len(records) == 1
    trace_record = records[0]
    assert trace_record["service_id"] == "otlp-svc"
    assert trace_record["trace_id"] == "c" * 32
    assert trace_record["log_entry"].level == "ERROR"
    assert "RuntimeError: trace boom" in trace_record["log_entry"].message
    assert trace_record["log_entry"].source_file == "handler.py"
    assert trace_record["log_entry"].line_number == 7
    with pytest.raises(ValueError):
        decode_otlp_traces({})


def test_otlp_http_routes_ingest_and_create_incidents(
        offline_server, isolated_incidents, monkeypatch):
    import main
    import api.ingestion as ingestion
    import asyncio

    async def no_queue(*args, **kwargs):
        return False
    monkeypatch.setattr(ingestion, "_queue_analysis_if_error", no_queue)
    service_id = "otlp-route-svc"
    payload = _otlp_log_payload(service=service_id)
    try:
        async def exercise():
            async with AsyncClient(transport=ASGITransport(app=main.app),
                                   base_url="http://testserver") as http:
                response = await http.post("/v1/logs", json=payload)
                assert response.status_code == 200
                assert response.json()["partialSuccess"] == {}
                trace_response = await http.post("/v1/traces", json={
                    "resourceSpans": [{
                        "resource": {"attributes": [
                            {"key": "service.name", "value": {"stringValue": service_id}},
                        ]},
                        "scopeSpans": [{"spans": [{
                            "traceId": "1" * 32, "spanId": "2" * 16, "name": "retry",
                            "status": {"code": 2},
                            "events": [{"name": "exception", "attributes": [
                                {"key": "exception.type", "value": {"stringValue": "Error"}},
                                {"key": "exception.message", "value": {"stringValue": "retry fail"}},
                            ]}],
                        }]}],
                    }],
                })
                assert trace_response.status_code == 200
                bad = await http.post("/v1/logs", json={})
                assert bad.status_code == 400
                wrong_type = await http.post("/v1/logs",
                                             headers={"content-type": "application/x-protobuf"},
                                             content=b"x")
                assert wrong_type.status_code == 415
                deep_json = ('{"resourceLogs":' + "[" * 3000 + "]" * 3000 + "}")
                deep_response = await http.post(
                    "/v1/logs", content=deep_json,
                    headers={"content-type": "application/json"})
                assert deep_response.status_code in (200, 400)
                if deep_response.status_code == 200:
                    assert deep_response.json()["partialSuccess"][
                        "rejectedLogRecords"] == 1

        asyncio.run(exercise())
        logs = main.manager.log_buffers.get(service_id, [])
        assert any("exploded" in entry.message for entry in logs)
        incidents = get_incident_store().list_incidents(service_id=service_id)["incidents"]
        assert len(incidents) == 2
        log_incident = next(item for item in incidents if "exploded" in item["title"])
        assert log_incident["environment"] == "prod"
        assert log_incident["release"] == "2.1.0"
    finally:
        main.manager.log_buffers.pop(service_id, None)
        main.manager._has_errors.pop(service_id, None)
        main.manager._log_sequences.pop(service_id, None)
        main.manager._log_write_failed.pop(service_id, None)


def test_metrics_request_ids_and_readiness(offline_server, isolated_incidents):
    import main
    import observability
    import asyncio

    observability.metrics.clear()

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            health = await http.get("/health", headers={
                "X-Request-ID": "req-123",
                "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01",
            })
            assert health.status_code == 200
            assert health.headers["x-request-id"] == "req-123"
            assert health.headers["x-trace-id"] == "a" * 32
            ready = await http.get("/readyz")
            assert ready.status_code == 200 and ready.json()["status"] == "ready"
            metrics = await http.get("/metrics")
            assert metrics.status_code == 200
            text = metrics.text
            assert "autocure_http_requests_total" in text
            assert 'path="/health"' in text
            assert "autocure_http_request_duration_seconds" in text

    asyncio.run(exercise())
    assert observability.parse_traceparent(
        "00-" + "f" * 32 + "-" + "0" * 16 + "-01") == "f" * 32
    assert observability.parse_traceparent("bad") is None
    formatter = observability.JsonFormatter()
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "hello", (), None)
    record.event = "structured"
    payload = json.loads(formatter.format(record))
    assert payload["message"] == "hello" and payload["level"] == "INFO"
    assert payload["event"] == "structured"
    before = observability.get_span_id()
    with observability.tracked_span("unit-test", {"kind": "test"}) as span:
        assert span["span_id"] and observability.get_span_id() == span["span_id"]
    assert observability.get_span_id() == before
    assert observability.metrics.histogram_count(
        "autocure_operation_duration_seconds",
        {"operation": "unit-test", "kind": "test"}) == 1


def test_incident_store_is_atomic_across_instances_and_uses_server_time(tmp_path):
    db_path = tmp_path / "shared.db"
    IncidentStore(db_path).close()

    def worker(n):
        store = IncidentStore(db_path)
        try:
            for _ in range(10):
                store.record_incident(
                    service_id="thread-svc", fingerprint="same", title="ValueError",
                    severity="high", log_entry={"message": "ValueError"},
                    timestamp="1999-01-01T00:00:00+00:00")
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(4)))
    store = IncidentStore(db_path)
    try:
        incident = store.get_incident(store.list_incidents(
            service_id="thread-svc")["incidents"][0]["id"])
        assert incident["occurrence_count"] == 40
        assert not incident["first_seen"].startswith("1999-")
        assert incident["first_seen"] <= incident["last_seen"]
        empty = store.list_incidents(service_ids=[], limit=7, offset=3)
        assert empty == {"incidents": [], "total": 0, "limit": 7, "offset": 3}
    finally:
        store.close()


def test_otlp_malformed_structures_are_rejected_or_ignored_safely():
    records, errors = decode_otlp_logs({"resourceLogs": [{"resource": "bad"}]})
    assert records == [] and "invalid resource" in errors
    records, errors = decode_otlp_logs({
        "resourceLogs": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "svc"}}]},
            "scopeLogs": [{
                "scope": "not-a-dict",
                "logRecords": [{"severityText": "ERROR",
                                "body": {"arrayValue": "bad"}}],
            }],
        }]
    })
    assert len(records) == 1 and records[0]["log_entry"].message == "[]"
    assert errors == []
    records, errors = decode_otlp_logs({
        "resourceLogs": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "svc"}}]},
            "scopeLogs": ["not-a-dict"],
        }]
    })
    assert records == [] and "invalid scopeLogs item" in errors
    records, errors = decode_otlp_logs({
        "resourceLogs": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "svc"}}]},
            "scopeLogs": [{
                "scope": {"name": "s"},
                "logRecords": [{
                    "severityText": "ERROR",
                    "body": {"kvlistValue": "bad"},
                    "attributes": [
                        {"key": "nested", "value": {"arrayValue": {"values": 5}}},
                    ],
                }],
            }],
        }]
    })
    assert len(records) == 1 and errors == []
    records, errors = decode_otlp_traces({
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "svc"}}]},
            "scopeSpans": [{
                "scope": {"name": "s"},
                "spans": [{
                    "traceId": "not-hex", "name": "x", "status": {"code": 2},
                    "events": "bad",
                }],
            }],
        }]
    })
    assert len(records) == 1 and records[0]["trace_id"] == ""
    assert errors == []


def test_otlp_analysis_queue_is_deduped_capped_and_keeps_trace_context(
        offline_server, isolated_incidents, monkeypatch):
    import main
    import api.ingestion as ingestion

    calls = []

    async def capture(main_mod, service_id, bounded, **kwargs):
        calls.append((service_id, bounded.metadata, bounded.message, kwargs))
        return True

    monkeypatch.setattr(ingestion, "_queue_analysis_if_error", capture)
    service_id = "otlp-dedupe-svc"

    def payload_for(messages):
        return {"resourceLogs": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": service_id}}]},
            "scopeLogs": [{
                "logRecords": [{
                    "severityText": "ERROR",
                    "body": {"stringValue": message},
                    "traceId": "d" * 32,
                } for message in messages],
            }],
        }]}

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            same = await http.post(
                "/v1/logs", json=payload_for(["ValueError: repeat"] * 3),
                headers={"traceparent": "00-" + "e" * 32 + "-" + "f" * 16 + "-01"})
            assert same.status_code == 200
            many = await http.post(
                "/v1/logs", json=payload_for(
                    [f"ValueError: distinct {word}" for word in
                     ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta")]))
            assert many.status_code == 200

    try:
        asyncio.run(exercise())
        assert len([c for c in calls if c[2] == "ValueError: repeat"]) == 1
        distinct = [c for c in calls if c[2].startswith("ValueError: distinct")]
        assert len(distinct) == ingestion.MAX_ANALYSIS_JOBS_PER_BATCH == 5
        assert all(c[1].get("trace_id") == "d" * 32 for c in calls)
        assert all(c[1].get("request_id") for c in calls)
        assert all(c[3].get("trace_id") == "d" * 32 for c in calls)
        assert all(c[3].get("request_id") for c in calls)

        # Non-error records must not consume the analysis-job batch cap.
        calls.clear()
        mixed_payload = {"resourceLogs": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": service_id}}]},
            "scopeLogs": [{
                "logRecords": [
                    {"severityText": "INFO",
                     "body": {"stringValue": f"INFO: noise {word}"}}
                    for word in ("alpha", "beta", "gamma", "delta", "epsilon")
                ] + [{"severityText": "ERROR",
                      "body": {"stringValue": "ValueError: after info noise"}}],
            }],
        }]}
        async def send_mixed():
            async with AsyncClient(transport=ASGITransport(app=main.app),
                                   base_url="http://testserver") as http:
                response = await http.post("/v1/logs", json=mixed_payload)
                assert response.status_code == 200

        asyncio.run(send_mixed())
        assert [c[2] for c in calls] == ["ValueError: after info noise"]
    finally:
        main.manager.log_buffers.pop(service_id, None)
        main.manager._has_errors.pop(service_id, None)
        main.manager._log_sequences.pop(service_id, None)
        main.manager._log_write_failed.pop(service_id, None)


def test_otlp_production_auth_traces_mismatch_and_incident_visibility(
        offline_server, isolated_incidents, monkeypatch):
    import main
    import api.ingestion as ingestion

    async def no_queue(*args, **kwargs):
        return False

    monkeypatch.setattr(ingestion, "_queue_analysis_if_error", no_queue)
    monkeypatch.setattr(main, "PROFILE", "production")
    admin = SimpleNamespace(id=1, username="admin", role="admin", disabled=False)
    record = SimpleNamespace(service_id="otlp-prod", username="admin")
    good_token = main.SERVICE_TOKEN_PREFIX + "real-format-token"
    monkeypatch.setattr(main._auth, "verify_service_token",
                        lambda token: record if token == good_token else None)
    monkeypatch.setattr(main._auth, "get_user_by_username",
                        lambda username: admin if username == "admin" else None)
    monkeypatch.setattr(main._auth, "get_session",
                        lambda token: admin if token == "admin-session" else None)
    monkeypatch.setattr(main, "_visible_user_ids", lambda user: {"otlp-prod"})
    main.user_registrations["otlp-prod"] = object()
    payload = _otlp_log_payload(message="ValueError: prod boom", service="otlp-prod")
    trace_payload = {
        "resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": "otlp-prod"}}]},
            "scopeSpans": [{"spans": [{
                "traceId": "9" * 32, "spanId": "8" * 16, "name": "prod span",
                "status": {"code": 2},
                "events": [{"name": "exception", "attributes": [
                    {"key": "exception.type", "value": {"stringValue": "Error"}},
                    {"key": "exception.message",
                     "value": {"stringValue": "trace prod boom"}}]}],
            }]}],
        }]
    }
    cross_service = _otlp_log_payload(service="otlp-other")
    try:
        async def exercise():
            async with AsyncClient(transport=ASGITransport(app=main.app),
                                   base_url="http://testserver") as http:
                auth = {"Authorization": "Bearer " + good_token}
                assert (await http.post("/v1/logs", json=payload)).status_code == 401
                assert (await http.post(
                    "/v1/logs", json=payload,
                    headers={"Authorization": "Bearer wrong"})).status_code == 401
                early_invalid = await http.post(
                    "/v1/logs", content=b"{not-json",
                    headers={"Authorization": "Bearer wrong",
                             "content-type": "application/json"})
                assert early_invalid.status_code == 401
                early_unknown = await http.post(
                    "/v1/logs", content=b"{not-json",
                    headers={"Authorization": "Bearer "
                             + main.SERVICE_TOKEN_PREFIX + "unknown-token",
                             "content-type": "application/json"})
                assert early_unknown.status_code == 401
                assert (await http.post(
                    "/v1/logs", json=payload,
                    headers={"Authorization": "Bearer " + main.SERVICE_TOKEN_PREFIX})).status_code == 401
                empty_payload = {"resourceLogs": []}
                unknown_empty = await http.post(
                    "/v1/logs", json=empty_payload,
                    headers={"Authorization": "Bearer "
                             + main.SERVICE_TOKEN_PREFIX + "unknown-token"})
                assert unknown_empty.status_code == 401
                assert (await http.post(
                    "/v1/logs", json=empty_payload, headers=auth)).status_code == 200
                assert (await http.post("/v1/logs", json=payload, headers=auth)).status_code == 200
                assert (await http.post("/v1/traces", json=trace_payload)).status_code == 401
                assert (await http.post("/v1/traces", json=trace_payload, headers=auth)).status_code == 200
                assert (await http.post(
                    "/v1/logs", json=cross_service, headers=auth)).status_code == 401
                malformed = await http.post(
                    "/v1/logs", json={"resourceLogs": [{"resource": "bad"}]},
                    headers=auth)
                assert malformed.status_code == 200
                assert malformed.json()["partialSuccess"]["rejectedLogRecords"] == 1
                listed = await http.get(
                    "/api/v1/incidents", params={"service_id": "otlp-prod"},
                    cookies={"session_token": "admin-session"})
                assert listed.status_code == 200
                assert listed.json()["total"] == 2

        asyncio.run(exercise())
        incidents = get_incident_store().list_incidents(service_id="otlp-prod")["incidents"]
        assert len(incidents) == 2
        assert any(incident["trace_id"] == "9" * 32 for incident in incidents)
    finally:
        main.user_registrations.pop("otlp-prod", None)
        main.manager.log_buffers.pop("otlp-prod", None)
        main.manager._has_errors.pop("otlp-prod", None)
        main.manager._log_sequences.pop("otlp-prod", None)
        main.manager._log_write_failed.pop("otlp-prod", None)


def test_analysis_job_propagates_trace_context_and_records_metrics(
        offline_server, isolated_incidents, monkeypatch):
    import main
    import observability

    observability.metrics.clear()
    captured = {}

    async def fake_analyze(user_id, entry, *, report_id=None):
        captured["trace_id"] = observability.get_trace_id()
        captured["request_id"] = observability.get_request_id()
        captured["span_id"] = observability.get_span_id()
        return {"status": "completed", "report_id": "report-1"}

    monkeypatch.setattr(main, "analyze_error", fake_analyze)
    entry = _entry("ValueError: traced", metadata={
        "trace_id": "a" * 32, "request_id": "req-analysis-1"})
    payload = main._normalize_job_payload(
        main.ANALYSIS_JOB_KIND,
        {"user_id": "trace-svc", "registration_target": "",
         "log_entry": entry.model_dump(mode="json")},
        truncate=True)
    job = SimpleNamespace(job_id="job-trace-1", kind=main.ANALYSIS_JOB_KIND,
                          payload=payload)
    main.user_registrations.pop("trace-svc", None)
    result = asyncio.run(main._execute_analysis_payload(job, context=None))
    assert result["status"] == "completed"
    assert captured == {
        "trace_id": "a" * 32,
        "request_id": "req-analysis-1",
        "span_id": captured["span_id"],
    }
    assert captured["span_id"]
    assert observability.get_trace_id() is None
    assert observability.metrics.counter_value(
        "autocure_analysis_total", {"status": "completed"}) == 1
    assert observability.metrics.histogram_count(
        "autocure_operation_duration_seconds",
        {"operation": "analysis", "kind": "analysis"}) == 1


def test_metrics_access_logging_cardinality_ws_jobs_and_production_auth(
        offline_server, isolated_incidents, monkeypatch):
    import main
    import observability

    observability.metrics.clear()

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            await http.get("/definitely-not-a-route-12345")
            await http.get("/another-missing-route-67890")

    asyncio.run(exercise())
    text = observability.prometheus_payload()
    assert 'path="unmatched"' in text
    assert "definitely-not-a-route" not in text and "another-missing" not in text

    # WebSocket counters/gauge.
    manager = main.manager
    ws = SimpleNamespace()
    uid = "metrics-ws-svc"
    manager.websockets.pop(uid, None)
    manager.active_connections.pop(uid, None)
    previous, _ = manager.register_connection(ws, uid)
    assert previous is None
    assert observability.metrics.counter_value(
        "autocure_ws_connections_total", {"event": "connected"}) == 1
    assert observability.metrics.gauge_value("autocure_ws_active_connections") == len(
        manager.active_connections)
    assert manager.disconnect(uid, ws) is True
    assert observability.metrics.counter_value(
        "autocure_ws_connections_total", {"event": "disconnected"}) == 1
    assert observability.metrics.gauge_value("autocure_ws_active_connections") == len(
        manager.active_connections)

    # Job counters/histograms through the executor wrapper.
    async def fake_impl(job, **kwargs):
        return {"status": "skipped"}

    monkeypatch.setattr(main, "_execute_claimed_job_impl", fake_impl)
    job = SimpleNamespace(job_id="metrics-job", kind=main.ANALYSIS_JOB_KIND,
                          payload={})
    result = asyncio.run(main._execute_claimed_job(job, mode="live"))
    assert result == {"status": "skipped"}
    labels = {"kind": main.ANALYSIS_JOB_KIND, "status": "skipped"}
    assert observability.metrics.counter_value("autocure_jobs_total", labels) == 1
    assert observability.metrics.histogram_count(
        "autocure_job_duration_seconds", labels) == 1

    # Structured JSON access logs are actually emitted.
    monkeypatch.setenv("AUTOCURE_LOG_JSON", "1")
    access = observability._access_logger()
    captured_lines = []

    class Capture(logging.Handler):
        def emit(self, record):
            captured_lines.append(access.handlers[0].formatter.format(record))

    handler = Capture()
    access.addHandler(handler)
    try:
        async def log_request():
            async with AsyncClient(transport=ASGITransport(app=main.app),
                                   base_url="http://testserver") as http:
                response = await http.get(
                    "/health", headers={"X-Request-ID": "json-req-1"})
                assert response.status_code == 200

        asyncio.run(log_request())
    finally:
        access.removeHandler(handler)
        monkeypatch.delenv("AUTOCURE_LOG_JSON", raising=False)
    records = [json.loads(line) for line in captured_lines if line.strip()]
    event = next(item for item in records if item.get("event") == "http_request")
    assert event["request_id"] == "json-req-1"
    assert event["path"] == "/health" and event["route"] == "/health"
    assert event["status"] == 200 and event["trace_id"]
    assert isinstance(event["duration_ms"], (int, float))

    # Production /metrics requires the bearer token or admin session.
    monkeypatch.setattr(main, "PROFILE", "production")
    metrics_token = "metrics-secret"
    monkeypatch.setenv("AUTOCURE_METRICS_TOKEN", metrics_token)
    monkeypatch.setattr(main._auth, "get_session",
                        lambda token: SimpleNamespace(role="admin")
                        if token == "admin-session" else None)

    async def metric_auth():
        async with AsyncClient(transport=ASGITransport(app=main.app),
                               base_url="http://testserver") as http:
            assert (await http.get("/metrics")).status_code == 401
            assert (await http.get(
                "/metrics", headers={"Authorization": "Bearer wrong"})).status_code == 401
            ok = await http.get(
                "/metrics",
                headers={"Authorization": "Bearer " + metrics_token})
            assert ok.status_code == 200 and "autocure_http_requests_total" in ok.text
            admin = await http.get(
                "/metrics", cookies={"session_token": "admin-session"})
            assert admin.status_code == 200

    asyncio.run(metric_auth())


def test_ai_usage_metrics_and_cost_accounting(monkeypatch):
    import observability
    observability.metrics.clear()
    monkeypatch.setenv("AUTOCURE_AI_INPUT_COST_PER_1K", "0.002")
    monkeypatch.setenv("AUTOCURE_AI_OUTPUT_COST_PER_1K", "0.006")
    observability.observe_ai_usage(
        "openai", "test-model", duration=0.25, prompt_tokens=1000,
        completion_tokens=500, success=True)
    labels = {"provider": "openai", "model": "test-model"}
    assert observability.metrics.counter_value(
        "autocure_ai_requests_total", {**labels, "status": "ok"}) == 1
    assert observability.metrics.counter_value(
        "autocure_ai_tokens_total", {**labels, "kind": "input"}) == 1000
    assert abs(observability.metrics.counter_value(
        "autocure_ai_cost_usd_total", labels) - 0.005) < 1e-9
    text = observability.prometheus_payload()
    assert "autocure_ai_requests_total" in text
    summary = observability.metrics_summary()
    assert summary["ai_requests"] == 1 and summary["ai_tokens"] == 1500
