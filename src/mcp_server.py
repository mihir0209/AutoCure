#!/usr/bin/env python3
"""AutoCure MCP stdio server exposing incident and durable-log tools.

Protocol: JSON-RPC 2.0 over newline-delimited stdin/stdout (MCP stdio transport).
Only stdout carries protocol messages; diagnostics go to stderr.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

SRC_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
os.environ.setdefault("AUTOCURE_PROFILE", "trusted-local")

from database.incident_store import get_incident_store  # noqa: E402
from database.incident_store import VALID_SEVERITIES, VALID_STATUSES  # noqa: E402


PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "autocure", "version": "2.0.0"}


class InvalidParams(ValueError):
    pass


def _int_arg(args: Dict[str, Any], key: str, default: int, *,
             minimum: int, maximum: int) -> int:
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidParams(f"{key} must be an integer")
    if not minimum <= value <= maximum:
        raise InvalidParams(f"{key} must be between {minimum} and {maximum}")
    return value

TOOLS = [
    {
        "name": "list_incidents",
        "description": "List grouped AutoCure incidents, newest first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service_id": {"type": "string"},
                "status": {"type": "string", "enum": sorted(VALID_STATUSES)},
                "severity": {"type": "string", "enum": sorted(VALID_SEVERITIES)},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                "offset": {"type": "integer", "minimum": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_incident",
        "description": "Get one incident including sample/latest logs.",
        "inputSchema": {
            "type": "object",
            "properties": {"incident_id": {"type": "string"}},
            "required": ["incident_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_incident",
        "description": "Update incident status, severity, or assignee.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "incident_id": {"type": "string"},
                "status": {"type": "string", "enum": sorted(VALID_STATUSES)},
                "severity": {"type": "string", "enum": sorted(VALID_SEVERITIES)},
                "assignee": {"type": ["string", "null"], "maxLength": 128},
            },
            "required": ["incident_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_service_logs",
        "description": "Read recent durable logs for a service from Redis.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 2000},
            },
            "required": ["service_id"],
            "additionalProperties": False,
        },
    },
]


def _get_redis_logs(service_id: str, limit: int = 100):
    host = os.getenv("REDIS_HOST", "").strip()
    if not host:
        raise RuntimeError("Redis not configured")
    import queue
    import threading

    result_q: queue.Queue = queue.Queue(maxsize=1)

    def _read():
        try:
            import redis
            port = int(os.getenv("REDIS_PORT", "6379"))
            db = int(os.getenv("REDIS_DB", "0"))
            password = os.getenv("REDIS_PASSWORD") or None
            client = redis.Redis(host=host, port=port, db=db, password=password,
                                 decode_responses=True, socket_timeout=1,
                                 socket_connect_timeout=1)
            try:
                key = f"autocure:logs:{service_id}"
                start = -max(1, min(int(limit), 2000))
                raw = client.lrange(key, start, -1)
            finally:
                try:
                    client.close()
                except Exception:
                    pass
            entries = []
            for item in raw:
                try:
                    entries.append(json.loads(item))
                except Exception:
                    continue
            result_q.put(("ok", entries))
        except Exception as exc:
            result_q.put(("error", exc))

    # Some platform DNS/firewall paths can ignore socket timeouts; bound the tool call.
    worker = threading.Thread(target=_read, daemon=True)
    worker.start()
    try:
        status, payload = result_q.get(timeout=4)
    except queue.Empty:
        raise TimeoutError("Redis log read timed out") from None
    if status == "error":
        raise payload
    return payload


def call_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(arguments, dict):
        raise InvalidParams("Tool arguments must be an object")
    args = arguments
    store = get_incident_store()
    if name == "list_incidents":
        service_id = args.get("service_id")
        if service_id is not None and (not isinstance(service_id, str)
                                       or len(service_id) > 128):
            raise InvalidParams("service_id must be a string up to 128 characters")
        status = args.get("status")
        if status is not None and (
                not isinstance(status, str) or status not in VALID_STATUSES):
            raise InvalidParams("Invalid status")
        severity = args.get("severity")
        if severity is not None and (not isinstance(severity, str)
                                     or severity not in VALID_SEVERITIES):
            raise InvalidParams("Invalid severity")
        result = store.list_incidents(
            service_id=service_id,
            status=status,
            severity=severity,
            limit=_int_arg(args, "limit", 100, minimum=1, maximum=500),
            offset=_int_arg(args, "offset", 0, minimum=0, maximum=1_000_000_000),
        )
        return {"ok": True, "result": result}
    if name == "get_incident":
        incident_id = args.get("incident_id")
        if not isinstance(incident_id, str) or not incident_id:
            return {"ok": False, "error": "incident_id is required"}
        incident = store.get_incident(incident_id)
        if incident is None:
            return {"ok": False, "error": "Incident not found"}
        return {"ok": True, "result": incident}
    if name == "update_incident":
        incident_id = args.get("incident_id")
        if not isinstance(incident_id, str) or not incident_id:
            return {"ok": False, "error": "incident_id is required"}
        existing = store.get_incident(incident_id)
        if existing is None:
            return {"ok": False, "error": "Incident not found"}
        previous_status = existing.get("status")
        assignee = args.get("assignee")
        if assignee is not None and (
                not isinstance(assignee, str) or len(assignee) > 128):
            raise InvalidParams("assignee must be a string up to 128 characters")
        update_status = args.get("status")
        if update_status is not None and (
                not isinstance(update_status, str) or update_status not in VALID_STATUSES):
            raise InvalidParams("Invalid status")
        update_severity = args.get("severity")
        if update_severity is not None and (
                not isinstance(update_severity, str)
                or update_severity not in VALID_SEVERITIES):
            raise InvalidParams("Invalid severity")
        clear_assignee = "assignee" in args and (assignee is None or assignee == "")
        try:
            updated = store.update_incident(
                incident_id,
                status=update_status,
                severity=update_severity,
                assignee=None if clear_assignee else assignee,
                clear_assignee=clear_assignee,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if updated is None:
            return {"ok": False, "error": "Incident not found"}
        try:
            from services.incidents import dispatch_incident_status_notification
            dispatch_incident_status_notification(updated, previous_status)
        except Exception as exc:
            print(f"Incident notification dispatch failed: {type(exc).__name__}",
                  file=sys.stderr)
        return {"ok": True, "result": updated}
    if name == "get_service_logs":
        service_id = args.get("service_id")
        if not isinstance(service_id, str) or not service_id:
            return {"ok": False, "error": "service_id is required"}
        limit = _int_arg(args, "limit", 100, minimum=1, maximum=2000)
        try:
            logs = _get_redis_logs(service_id, limit)
        except Exception as exc:
            return {"ok": False, "error": f"Log store unavailable: {type(exc).__name__}"}
        return {"ok": True, "result": {"service_id": service_id, "logs": logs}}
    return {"ok": False, "error": f"Unknown tool: {name}"}


def handle_request(message: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}
    is_notification = "id" not in message

    def result_response(payload):
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": payload}

    def error_response(code, text):
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": text}}

    if method == "initialize":
        return result_response({
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        })
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return result_response({})
    if method == "tools/list":
        return result_response({"tools": TOOLS})
    if method == "tools/call":
        if not isinstance(params, dict):
            return error_response(-32602, "Invalid params")
        name = params.get("name")
        if not isinstance(name, str):
            return error_response(-32602, "Tool name required")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return error_response(-32602, "Tool arguments must be an object")
        try:
            outcome = call_tool(name, arguments)
        except InvalidParams as exc:
            return error_response(-32602, str(exc))
        if outcome.get("ok"):
            content = [{
                "type": "text",
                "text": json.dumps(outcome["result"], ensure_ascii=True, default=str),
            }]
            return result_response({"content": content, "isError": False})
        return result_response({
            "content": [{"type": "text", "text": str(outcome.get("error"))}],
            "isError": True,
        })
    return error_response(-32601, f"Method not found: {method}")


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            response = {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        else:
            try:
                response = handle_request(message)
            except Exception as exc:
                response = {
                    "jsonrpc": "2.0",
                    "id": message.get("id") if isinstance(message, dict) else None,
                    "error": {"code": -32603, "message": f"Internal error: {type(exc).__name__}"},
                }
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=True) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
