"""
Main FastAPI Server for the Self-Healing Software System v2.0
WebSocket-based log streaming, error detection, and fix proposal system.

Live analysis produces proposals. The dashboard has a separate apply action.
- Error detection from live logs via WebSocket
- AST-based root cause analysis
- Fix proposals via email with interactive AST visualization
- Code review for PRs
"""

import asyncio
import sys
import time
from time import perf_counter as _perf_counter
import hmac
import hashlib
import os
import importlib.metadata as importlib_metadata
from pathlib import Path
from html import escape
from typing import Dict, Optional
from urllib.parse import quote
from datetime import datetime, timezone
from uuid import uuid4
from contextlib import asynccontextmanager
from collections.abc import Mapping
import json
import re

from fastapi import APIRouter, FastAPI, WebSocket, WebSocketDisconnect, HTTPException, BackgroundTasks, Query, Request, Form, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, FileResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
import uvicorn

# Add src to path before importing local modules (supports `python -m src.main`).
sys.path.insert(0, str(Path(__file__).parent))

from access_control import (
    SAFE_METHODS, csrf_fetch_script, csrf_matches, generate_csrf_token,
    is_admin_only, is_api_path, is_docs_path, is_public_path,
    report_id_from_path, service_id_from_path, valid_service_id,
    valid_websocket_origin, validate_account_credentials,
)
from request_limits import (
    BodyLimitMiddleware, RequestLimitError, ZipLimits, truncate_text,
    validate_webhook_signature,
)
from distributed import (
    EVENTS_CHANNEL, LIVE_CONNECTION_HEARTBEAT_SECONDS,
    LIVE_CONNECTION_KEY_PREFIX, LIVE_CONNECTION_TTL_SECONDS,
    PUBLISH_LOCK_PREFIX, acquire_lock, claim_live_connection, lock_exists,
    live_connection_key, publish_event, release_live_connection, release_lock,
    renew_live_connection, renew_lock, restore_live_connection, worker_origin,
)

try:
    from config import load_config, get_config, validate_profile_settings
    from runtime_profile import StartupConfigurationError
    config = get_config()
    runtime = validate_profile_settings(config)
except Exception as exc:
    raise SystemExit(f"AutoCure configuration error: {exc}") from None

from utils.logger import setup_colored_logger, get_ws_log_buffer
from utils.models import (
    LogEntry, DetectedError, WebSocketMessage, WebSocketConnection,
    UserRegistration, RepositoryInfo, PRInfo, ErrorSeverity,
)
from observability import (
    ObservabilityMiddleware, metrics, bind_trace_context, reset_request_context,
    tracked_span, observe_analysis, observe_job, observe_ws_connection,
)
from services.incidents import record_log_incident
from api.incidents import router as incidents_router
from api.observability import router as observability_router
from api.ingestion import router as ingestion_router
from api.github_app import router as github_app_router
from services import (
    get_log_analyzer, get_ast_service, get_ai_analyzer, get_email_service,
    get_github_service, LogAnalyzer, get_ast_trace_service, get_confidence_validator,
)
from database.report_store import (
    get_report_store, REPORTS_DIR, save_html_report, validate_report_id,
)
from database.token_store import get_token_store
from database.job_store import get_job_store
from services.github_service import PublicationCheckpointError
from auth import (
    SERVICE_TOKEN_PREFIX, SESSION_TTL_SECONDS, get_auth_manager,
    valid_service_token_format,
)

logger = setup_colored_logger("server")
config.profile = runtime.profile
config.server.host = runtime.host
PROFILE = runtime.profile
COOKIE_SECURE = config.cookie_secure
WORKER_ORIGIN = worker_origin()
PUBLISH_JOB_KIND = 'publish_review'
ANALYSIS_JOB_KIND = 'analyze_log'
REVIEW_BRANCH_JOB_KIND = 'review_branch'
REVIEW_PR_JOB_KIND = 'review_pr'
REVIEW_COMMIT_JOB_KIND = 'review_commit'
CHECKOUT_ATTACH_JOB_KIND = 'checkout_attach'
CHECKOUT_PULL_JOB_KIND = 'checkout_pull'
DURABLE_JOB_KINDS = (
    PUBLISH_JOB_KIND, ANALYSIS_JOB_KIND, REVIEW_BRANCH_JOB_KIND,
    REVIEW_PR_JOB_KIND, REVIEW_COMMIT_JOB_KIND, CHECKOUT_ATTACH_JOB_KIND,
    CHECKOUT_PULL_JOB_KIND,
)
JOB_LEASE_SECONDS = 120
JOB_HEARTBEAT_SECONDS = 30
JOB_POLL_SECONDS = 1.0
JOB_MAX_ATTEMPTS = 3
JOB_RETRY_DELAYS = (5, 30, 120)
JOB_DEFER_TIMEOUT_SECONDS = 3600.0
JOB_LOCK_RETRY_SECONDS = 5
JOB_ORPHAN_SECONDS = 86400
REGISTRATION_EVENT_KIND = 'registration'
REGISTRATION_SYNC_SECONDS = 10.0
LIVE_CLOSE_EVENT_KIND = 'close_service_connection'
CLEAR_LOGS_EVENT_KIND = 'clear_service_logs'
SERVICE_LOG_MAX_ENTRIES = 2000
CHECKOUT_LOCK_PREFIX = 'autocure:checkout:'
CHECKOUT_LOCK_TTL = 300
CHECKOUT_RENEW_SECONDS = 100
CHECKOUT_LOCK_WAIT_SECONDS = 30.0
CHECKOUT_LOCK_POLL_SECONDS = 0.1
CHECKOUT_ATTACH_MAX_ATTEMPTS = 3
CHECKOUT_ATTACH_RETRY_DELAYS = (5.0, 30.0, 120.0)
CHECKOUT_ATTACH_DEFER_SECONDS = 5.0


class JobError(Exception):
    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class JobDeferred(Exception):
    def __init__(self, delay: float = 0.0):
        super().__init__('Job deferred')
        try:
            self.delay = max(0.0, float(delay or 0.0))
        except (TypeError, ValueError):
            self.delay = 0.0


class JobStoreUnavailable(Exception):
    pass


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _active_redis():
    try:
        from database.redis_service import redis_service
        if redis_service._initialized and redis_service.redis is not None:
            return redis_service.redis
    except Exception:
        pass
    return None


def _build_live_claim_value(user_id: str, connection_id: str,
                            connected_at: str) -> str:
    payload = {
        "connection_id": connection_id,
        "worker": WORKER_ORIGIN,
        "user_id": user_id,
        "connected_at": connected_at,
    }
    value = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if len(value.encode("utf-8")) > 1024:
        raise ValueError("Live claim value too large")
    return value


def _parse_live_claim(raw, expected_user_id: str):
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str) or not raw:
        return None
    if len(raw.encode("utf-8")) > 1024:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    user_id = data.get("user_id")
    connection_id = data.get("connection_id")
    worker = data.get("worker")
    connected_at = data.get("connected_at")
    if (user_id != expected_user_id
            or not isinstance(user_id, str)
            or not 1 <= len(user_id) <= 128
            or not valid_service_id(user_id)):
        return None
    if not isinstance(connection_id, str) or not 1 <= len(connection_id) <= 64:
        return None
    if not isinstance(worker, str) or not 1 <= len(worker) <= 128:
        return None
    if not isinstance(connected_at, str) or not 1 <= len(connected_at) <= 64:
        return None
    return {
        "connection_id": connection_id,
        "worker": worker,
        "user_id": user_id,
        "connected_at": connected_at,
    }

try:
    _auth = get_auth_manager(profile=runtime.profile)
    if runtime.profile == "production":
        _auth.ensure_production_bootstrap(
            runtime.bootstrap_admin_username, runtime.bootstrap_admin_password
        )
except Exception as exc:
    raise SystemExit(f"AutoCure bootstrap error: {type(exc).__name__}") from None


# ============================================================================
# WebSocket Connection Manager
# ============================================================================

class ConnectionManager:
    """Manages WebSocket connections from user services."""
    
    def __init__(self):
        # user_id -> WebSocketConnection
        self.active_connections: Dict[str, WebSocketConnection] = {}
        # user_id -> WebSocket
        self.websockets: Dict[str, WebSocket] = {}
        # user_id -> list of recent log entries
        self.log_buffers: Dict[str, list[LogEntry]] = {}
        # Track whether each user buffer contains errors (prevents auto-flush)
        self._has_errors: Dict[str, bool] = {}
        self.dashboard_sockets: list[WebSocket] = []
        self.dashboard_users: Dict[WebSocket, str] = {}
        self.dashboard_tokens: Dict[WebSocket, str] = {}
        self.service_tokens: Dict[WebSocket, str] = {}
        self.service_users: Dict[WebSocket, str] = {}
        self.service_ids: Dict[WebSocket, str] = {}
        self.service_kinds: Dict[WebSocket, str] = {}
        self.live_claims: Dict[WebSocket, tuple[str, str]] = {}
        self.live_claim_releases: set[tuple[str, str]] = set()
        self.live_release_tasks: set[asyncio.Task] = set()
        self._log_write_tails: Dict[str, asyncio.Task] = {}
        self._log_generations: Dict[str, int] = {}
        self._log_sequences: Dict[str, list[int]] = {}
        self._log_write_failed: Dict[str, int] = {}
        self.tasks: set[asyncio.Task] = set()

    def schedule(self, coroutine):
        try:
            task = asyncio.create_task(coroutine)
        except RuntimeError:
            coroutine.close()
            raise
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task
        
    def _remove_service_metadata(self, websocket: WebSocket):
        self.service_tokens.pop(websocket, None)
        self.service_users.pop(websocket, None)
        self.service_ids.pop(websocket, None)
        self.service_kinds.pop(websocket, None)

    def register_connection(self, websocket: WebSocket, user_id: str, *,
                            username: Optional[str] = None,
                            token: Optional[str] = None,
                            auth_kind: str = 'session',
                            connection_id: Optional[str] = None):
        """Install connection maps/metadata synchronously (no await)."""
        if connection_id is None:
            connection_id = str(uuid4())
        elif (not isinstance(connection_id, str) or not connection_id
              or len(connection_id) > 64):
            raise ValueError("Invalid connection id")
        previous = self.websockets.get(user_id)
        if previous is not None:
            self._remove_service_metadata(previous)
        self.websockets[user_id] = websocket
        self.active_connections[user_id] = WebSocketConnection(
            connection_id=connection_id,
            user_id=user_id,
            connected_at=datetime.now(timezone.utc),
        )
        self.log_buffers.setdefault(user_id, [])
        observe_ws_connection("connected", len(self.active_connections))
        if (isinstance(username, str) and username
                and isinstance(token, str) and token):
            self.service_users[websocket] = username
            self.service_tokens[websocket] = _token_hash(token)
            self.service_ids[websocket] = user_id
            self.service_kinds[websocket] = (
                'service_token' if auth_kind == 'service_token' else 'session')
        return previous, connection_id

    async def connect(self, websocket: WebSocket, user_id: str, *,
                      username: Optional[str] = None,
                      token: Optional[str] = None,
                      connection_id: Optional[str] = None):
        """Accept a new WebSocket connection from a user's service."""
        await websocket.accept()
        previous, connection_id = self.register_connection(
            websocket, user_id, username=username, token=token,
            connection_id=connection_id)
        if previous is not None:
            try:
                await previous.close(code=1000)
            except (RuntimeError, WebSocketDisconnect, OSError):
                pass
        if self.websockets.get(user_id) is websocket:
            logger.info(f"✓ WebSocket connected: user={truncate_text(user_id, 128)}, conn={connection_id[:8]}")
        return previous, connection_id

    def _schedule_claim_release(self, service_id: str, value: str,
                                redis=None):
        if not isinstance(service_id, str) or not service_id:
            return
        if not isinstance(value, str) or not value:
            return
        if redis is None:
            redis = _active_redis()
        if redis is None:
            return
        self.live_claim_releases.add((service_id, value))

        async def release():
            try:
                await release_live_connection(redis, service_id, value)
            except Exception as exc:
                logger.warning("Live claim release failed: %s", type(exc).__name__)
                return
            self.live_claim_releases.discard((service_id, value))

        try:
            task = self.schedule(release())
        except RuntimeError:
            return
        self.live_release_tasks.add(task)

        def _done(done_task):
            self.live_release_tasks.discard(done_task)

        task.add_done_callback(_done)

    def disconnect(self, user_id: str, websocket: WebSocket):
        """An older connection's cleanup must leave its replacement alone."""
        claim = self.live_claims.pop(websocket, None)
        if claim is not None:
            self._schedule_claim_release(*claim)
        self._remove_service_metadata(websocket)
        if self.websockets.get(user_id) is not websocket:
            return False
        self.active_connections.pop(user_id, None)
        self.websockets.pop(user_id, None)
        observe_ws_connection("disconnected", len(self.active_connections))
            
        logger.info(f"✗ WebSocket disconnected: user={truncate_text(user_id, 128)}")
        return True
        
    def _publish(self, kind: str, payload: dict):
        redis = _active_redis()
        if redis is None:
            return
        try:
            self.schedule(publish_event(redis, WORKER_ORIGIN, kind, payload))
        except RuntimeError:
            pass

    async def _send_message_local(self, user_id: str, message: WebSocketMessage):
        websocket = self.websockets.get(user_id)
        if websocket is not None:
            try:
                await websocket.send_json(message.model_dump(mode='json'))
            except Exception as e:
                logger.debug(f"Could not send WebSocket message to user {user_id}: {e}")
                self.disconnect(user_id, websocket)

    async def send_message(self, user_id: str, message: WebSocketMessage):
        """Send a message to a specific user's service locally and across workers."""
        await self._send_message_local(user_id, message)
        self._publish("service_message", {"user_id": user_id,
                                          "message": message.model_dump(mode='json')})
            
    async def broadcast(self, message: WebSocketMessage):
        """Broadcast a message to all connected services."""
        for user_id in list(self.websockets):
            await self.send_message(user_id, message)
        # Also forward to dashboard watchers
        await self.broadcast_dashboard(message.model_dump(mode='json'))

    # ──── Dashboard watchers ────
    async def add_dashboard(self, ws: WebSocket, username: Optional[str] = None,
                            token: Optional[str] = None):
        await ws.accept()
        self.dashboard_sockets.append(ws)
        if username:
            self.dashboard_users[ws] = username
        if token:
            self.dashboard_tokens[ws] = _token_hash(token)

    def remove_dashboard(self, ws: WebSocket):
        if ws in self.dashboard_sockets:
            self.dashboard_sockets.remove(ws)
        self.dashboard_users.pop(ws, None)
        self.dashboard_tokens.pop(ws, None)

    async def close_dashboard_for(self, username: str):
        for ws in list(self.dashboard_sockets):
            if self.dashboard_users.get(ws) == username:
                try:
                    await ws.close(code=1008)
                except Exception:
                    pass
                self.remove_dashboard(ws)

    async def close_dashboard_for_token_hashes(self, hashes):
        wanted = {h for h in (hashes or []) if isinstance(h, str)}
        if not wanted:
            return
        for ws in list(self.dashboard_sockets):
            if self.dashboard_tokens.get(ws) in wanted:
                try:
                    await ws.close(code=1008)
                except Exception:
                    pass
                self.remove_dashboard(ws)

    async def close_dashboard_for_token(self, token: str):
        if isinstance(token, str) and token:
            await self.close_dashboard_for_token_hashes({_token_hash(token)})

    async def close_service_for(self, username: str):
        if not isinstance(username, str) or not username:
            return
        for websocket in list(self.service_users):
            if self.service_users.get(websocket) != username:
                continue
            if self.service_kinds.get(websocket) == 'service_token':
                continue
            user_id = self.service_ids.get(websocket)
            if isinstance(user_id, str) and user_id:
                self.disconnect(user_id, websocket)
            else:
                self._remove_service_metadata(websocket)
            try:
                await websocket.close(code=1008)
            except Exception:
                pass
            self._remove_service_metadata(websocket)

    async def close_service_for_token_hashes(self, hashes):
        if isinstance(hashes, (str, bytes, bytearray, Mapping)):
            return
        try:
            values = list(hashes)
        except TypeError:
            return
        wanted = {h for h in values if isinstance(h, str) and h}
        if not wanted:
            return
        for websocket in list(self.service_tokens):
            if self.service_tokens.get(websocket) not in wanted:
                continue
            user_id = self.service_ids.get(websocket)
            if isinstance(user_id, str) and user_id:
                self.disconnect(user_id, websocket)
            else:
                self._remove_service_metadata(websocket)
            try:
                await websocket.close(code=1008)
            except Exception:
                pass
            self._remove_service_metadata(websocket)

    async def close_service_for_token(self, token: str):
        if isinstance(token, str) and token:
            await self.close_service_for_token_hashes({_token_hash(token)})

    def _bound_dashboard_data(self, data: dict) -> dict:
        serialized = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        if len(serialized) > config.max_ws_message_bytes:
            return {"type": "event_truncated", "timestamp": datetime.now(timezone.utc).isoformat()}
        return data

    async def _broadcast_dashboard_local(self, data: dict):
        data = self._bound_dashboard_data(data)
        for ws in list(self.dashboard_sockets):
            try:
                await ws.send_json(data)
            except Exception:
                self.remove_dashboard(ws)

    async def broadcast_dashboard(self, data: dict):
        """Send a bounded event to local dashboard sockets and other workers."""
        data = self._bound_dashboard_data(data)
        await self._broadcast_dashboard_local(data)
        self._publish("dashboard", data)

    def _live_claim_is_current(self, websocket, user_id, connection_id):
        connection = self.active_connections.get(user_id)
        return (
            self.websockets.get(user_id) is websocket
            and connection is not None
            and connection.connection_id == connection_id
        )

    async def claim_live_socket(self, websocket, user_id, connection_id):
        if not self._live_claim_is_current(websocket, user_id, connection_id):
            return False
        redis = _active_redis()
        if redis is None:
            if config.workers > 1:
                self.disconnect(user_id, websocket)
                await _close_log_websocket(websocket, 1011)
                return False
            return True
        connection = self.active_connections.get(user_id)
        try:
            value = _build_live_claim_value(
                user_id, connection_id, connection.connected_at.isoformat())
        except Exception as exc:
            logger.warning("Live claim build failed: %s", type(exc).__name__)
            if config.workers > 1:
                self.disconnect(user_id, websocket)
                await _close_log_websocket(websocket, 1011)
                return False
            return self._live_claim_is_current(websocket, user_id, connection_id)
        try:
            previous, previous_pttl = await claim_live_connection(
                redis, user_id, value, LIVE_CONNECTION_TTL_SECONDS)
        except Exception as exc:
            logger.warning("Live claim failed: %s", type(exc).__name__)
            try:
                await release_live_connection(redis, user_id, value)
            except Exception as cleanup_exc:
                logger.warning("Live claim cleanup failed: %s",
                               type(cleanup_exc).__name__)
            if config.workers > 1:
                if self._live_claim_is_current(websocket, user_id, connection_id):
                    self.disconnect(user_id, websocket)
                    await _close_log_websocket(websocket, 1011)
                return False
            return self._live_claim_is_current(websocket, user_id, connection_id)
        if not self._live_claim_is_current(websocket, user_id, connection_id):
            try:
                await restore_live_connection(
                    redis, user_id, value, previous, previous_pttl)
            except Exception as exc:
                logger.warning("Live claim rollback failed: %s", type(exc).__name__)
            return False
        self.live_claims[websocket] = (user_id, value)
        if previous is not None and previous != value:
            parsed = _parse_live_claim(previous, user_id)
            if parsed is not None:
                if parsed["connection_id"] != connection_id:
                    self._publish(LIVE_CLOSE_EVENT_KIND, {
                        "user_id": user_id,
                        "connection_id": parsed["connection_id"],
                    })
            else:
                logger.warning("Live claim previous value ignored: invalid payload")
        return True

    async def renew_live_claims(self, redis):
        if redis is None:
            return
        for websocket, (user_id, value) in list(self.live_claims.items()):
            if self.websockets.get(user_id) is not websocket:
                self.live_claims.pop(websocket, None)
                try:
                    await release_live_connection(redis, user_id, value)
                except Exception as exc:
                    logger.warning("Live claim release failed: %s",
                                   type(exc).__name__)
                    self._schedule_claim_release(user_id, value, redis=redis)
                continue
            try:
                renewed = await renew_live_connection(
                    redis, user_id, value, LIVE_CONNECTION_TTL_SECONDS)
            except Exception as exc:
                logger.warning("Live claim renewal failed: %s",
                               type(exc).__name__)
                continue
            if not renewed:
                self.live_claims.pop(websocket, None)
                self.disconnect(user_id, websocket)
                await _close_log_websocket(websocket, 1000)

    async def release_live_claims(self, redis):
        if redis is None:
            return
        for websocket, (user_id, value) in list(self.live_claims.items()):
            try:
                await release_live_connection(redis, user_id, value)
            except Exception as exc:
                logger.warning("Live claim release failed: %s",
                               type(exc).__name__)

    async def drain_pending_claim_releases(self, redis=None):
        if self.live_release_tasks:
            await asyncio.gather(*list(self.live_release_tasks),
                                 return_exceptions=True)
        redis = redis if redis is not None else _active_redis()
        if redis is None:
            return
        for user_id, value in list(self.live_claim_releases):
            try:
                await release_live_connection(redis, user_id, value)
            except Exception as exc:
                logger.warning("Live claim release failed: %s",
                               type(exc).__name__)
                continue
            self.live_claim_releases.discard((user_id, value))

    async def connection_snapshot(self):
        redis = _active_redis()
        if redis is not None and hasattr(redis, "scan_iter"):
            snapshot = {}
            try:
                keys = []
                async for key in redis.scan_iter(
                        match=f"{LIVE_CONNECTION_KEY_PREFIX}*", count=100):
                    keys.append(key)
                for key in keys:
                    key_text = key.decode("utf-8", errors="replace") if isinstance(
                        key, bytes) else str(key)
                    if not key_text.startswith(LIVE_CONNECTION_KEY_PREFIX):
                        continue
                    service_id = key_text[len(LIVE_CONNECTION_KEY_PREFIX):]
                    raw = await redis.get(key_text)
                    if isinstance(raw, bytes):
                        if len(raw) > 1024:
                            logger.warning("Live connection entry ignored: oversized")
                            continue
                        try:
                            raw = raw.decode("utf-8")
                        except UnicodeDecodeError:
                            logger.warning("Live connection entry ignored: invalid JSON")
                            continue
                    if not isinstance(raw, str) or not raw:
                        continue
                    if len(raw.encode("utf-8")) > 1024:
                        logger.warning("Live connection entry ignored: oversized")
                        continue
                    try:
                        data = json.loads(raw)
                    except (TypeError, ValueError):
                        logger.warning("Live connection entry ignored: invalid JSON")
                        continue
                    if not isinstance(data, dict):
                        logger.warning("Live connection entry ignored: invalid payload")
                        continue
                    connection_id = data.get("connection_id")
                    worker = data.get("worker")
                    connected_at = data.get("connected_at")
                    if (not valid_service_id(service_id)
                            or len(service_id) > 128
                            or data.get("user_id") != service_id):
                        logger.warning("Live connection entry ignored: invalid service")
                        continue
                    if (not isinstance(connection_id, str)
                            or not 1 <= len(connection_id) <= 64
                            or not isinstance(worker, str)
                            or not 1 <= len(worker) <= 128
                            or not isinstance(connected_at, str)
                            or not 1 <= len(connected_at) <= 64):
                        logger.warning("Live connection entry ignored: invalid fields")
                        continue
                    snapshot[service_id] = {
                        "connection_id": connection_id,
                        "worker": worker,
                        "connected_at": connected_at,
                    }
                if config.workers == 1:
                    for uid, ws in self.websockets.items():
                        if ws in self.live_claims:
                            continue
                        connection = self.active_connections.get(uid)
                        if connection is not None:
                            snapshot.setdefault(uid, {
                                "connection_id": connection.connection_id,
                                "worker": WORKER_ORIGIN,
                                "connected_at": connection.connected_at.isoformat(),
                            })
                return snapshot
            except Exception as exc:
                logger.warning("Live connection snapshot failed: %s",
                               type(exc).__name__)
        return {
            uid: {
                "connection_id": connection.connection_id,
                "worker": WORKER_ORIGIN,
                "connected_at": connection.connected_at.isoformat(),
            }
            for uid, connection in self.active_connections.items()
        }

    async def is_connected(self, user_id: str) -> bool:
        return user_id in await self.connection_snapshot()

    def _enqueue_log_append(self, user_id: str, entry_data: dict,
                            generation: int):
        if _active_redis() is None:
            return
        previous = self._log_write_tails.get(user_id)

        async def persist():
            if previous is not None:
                try:
                    await previous
                except Exception:
                    pass
            try:
                from utils import cache
                ok = await cache.append_service_log(user_id, entry_data)
            except Exception as exc:
                logger.warning("Service log append failed: %s", type(exc).__name__)
                ok = False
            if ok is not True:
                self._record_log_write_failure(user_id, generation)

        coro = persist()
        try:
            task = self.schedule(coro)
        except RuntimeError:
            return
        self._log_write_tails[user_id] = task

    def _record_log_write_failure(self, user_id: str, generation: int):
        current = self._log_write_failed.get(user_id, 0)
        if generation > current:
            self._log_write_failed[user_id] = generation

    async def flush_service_log_writes(self, user_id: str):
        while True:
            task = self._log_write_tails.get(user_id)
            if task is None:
                return
            try:
                await task
            except Exception as exc:
                logger.warning("Service log write failed: %s",
                               type(exc).__name__)
            if self._log_write_tails.get(user_id) is task:
                self._log_write_tails.pop(user_id, None)

    async def flush_all_service_log_writes(self):
        for user_id in list(self._log_write_tails):
            await self.flush_service_log_writes(user_id)

    async def get_service_logs(self, user_id: str) -> list[LogEntry]:
        await self.flush_service_log_writes(user_id)
        redis = _active_redis()
        if redis is not None and user_id not in self._log_write_failed:
            from utils import cache
            raw_entries = await cache.get_service_logs(user_id)
            if raw_entries is not None:
                entries = []
                invalid = 0
                for raw_entry in raw_entries:
                    try:
                        entries.append(LogEntry.model_validate(raw_entry))
                    except Exception:
                        invalid += 1
                if invalid:
                    logger.warning("Durable log entries ignored: %d", invalid)
                return entries
        return list(self.log_buffers.get(user_id, []))

    async def has_service_errors(self, user_id: str) -> bool:
        logs = await self.get_service_logs(user_id)
        return any(log.level.upper() in ("ERROR", "FATAL", "CRITICAL")
                   for log in logs)

    def clear_local_service_logs(self, user_id: str):
        self.log_buffers.pop(user_id, None)
        self._has_errors.pop(user_id, None)
        self._log_sequences.pop(user_id, None)
        self._log_write_failed.pop(user_id, None)

    def _ensure_log_sequences(self, user_id: str) -> list[int]:
        buffer = self.log_buffers.get(user_id, [])
        sequences = self._log_sequences.get(user_id)
        if not isinstance(sequences, list):
            sequences = []
        if len(sequences) != len(buffer):
            if len(sequences) > len(buffer):
                sequences = sequences[-len(buffer):] if buffer else []
            else:
                sequences = list(sequences) + [0] * (len(buffer) - len(sequences))
        self._log_sequences[user_id] = sequences
        return sequences

    def _remove_log_entries_through(self, user_id: str, boundary: int):
        buffer = self.log_buffers.get(user_id, [])
        sequences = self._ensure_log_sequences(user_id)
        remaining = []
        remaining_sequences = []
        for entry, sequence in zip(buffer, sequences):
            if sequence > boundary:
                remaining.append(entry)
                remaining_sequences.append(sequence)
        if remaining:
            self.log_buffers[user_id] = remaining
            self._log_sequences[user_id] = remaining_sequences
            self._has_errors[user_id] = any(
                isinstance(entry, LogEntry)
                and entry.level.upper() in ("ERROR", "FATAL", "CRITICAL")
                for entry in remaining)
        else:
            self.log_buffers.pop(user_id, None)
            self._has_errors.pop(user_id, None)
            self._log_sequences.pop(user_id, None)

    async def clear_service_logs(self, user_id: str, *, publish: bool = True,
                                 best_effort: bool = True) -> bool:
        from utils import cache
        if _active_redis() is None and user_id not in self._log_write_tails:
            self.clear_local_service_logs(user_id)
            if publish:
                self._publish(CLEAR_LOGS_EVENT_KIND, {"user_id": user_id})
            return True
        self._ensure_log_sequences(user_id)
        boundary = self._log_generations.get(user_id, 0)
        previous = self._log_write_tails.get(user_id)

        async def clear_runner():
            if previous is not None:
                try:
                    await previous
                except Exception:
                    pass
            redis = _active_redis()
            if redis is not None:
                ok = await cache.clear_service_logs(user_id)
                if not ok:
                    logger.warning("Service log clear failed for %s",
                                   truncate_text(user_id, 128))
                    return False
            self._remove_log_entries_through(user_id, boundary)
            marker = self._log_write_failed.get(user_id)
            if marker is not None and marker <= boundary:
                self._log_write_failed.pop(user_id, None)
            if publish:
                self._publish(CLEAR_LOGS_EVENT_KIND, {"user_id": user_id})
            return True

        coro = clear_runner()
        try:
            task = self.schedule(coro)
        except RuntimeError:
            if _active_redis() is not None:
                return False
            self._remove_log_entries_through(user_id, boundary)
            marker = self._log_write_failed.get(user_id)
            if marker is not None and marker <= boundary:
                self._log_write_failed.pop(user_id, None)
            if publish:
                self._publish(CLEAR_LOGS_EVENT_KIND, {"user_id": user_id})
            return True
        self._log_write_tails[user_id] = task

        def _clear_tail(done_task):
            if self._log_write_tails.get(user_id) is done_task:
                self._log_write_tails.pop(user_id, None)

        task.add_done_callback(_clear_tail)
        return await task

    def add_log(self, user_id: str, log_entry: LogEntry, *, publish: bool = True):
        """Add a bounded log entry to the user's buffer (UTF-8 byte limits)."""
        entry = _bounded_entry_copy(user_id, log_entry)
        log_entry = entry
        sequences = self._ensure_log_sequences(user_id)
        if user_id not in self.log_buffers:
            self.log_buffers[user_id] = []
            sequences = self._log_sequences[user_id] = []
        self.log_buffers[user_id].append(log_entry)
        generation = self._log_generations.get(user_id, 0) + 1
        self._log_generations[user_id] = generation
        sequences.append(generation)

        # Track error presence (prevents auto-flush)
        if log_entry.level.upper() in ("ERROR", "FATAL", "CRITICAL"):
            self._has_errors[user_id] = True

        # Keep only last 2000 logs
        if len(self.log_buffers[user_id]) > SERVICE_LOG_MAX_ENTRIES:
            self.log_buffers[user_id] = self.log_buffers[user_id][-SERVICE_LOG_MAX_ENTRIES:]
            self._log_sequences[user_id] = sequences[-SERVICE_LOG_MAX_ENTRIES:]
            self._has_errors[user_id] = any(item.level.upper() in ('ERROR', 'FATAL', 'CRITICAL')
                                            for item in self.log_buffers[user_id])

        # Persist full entry to durable Redis list only for local ingress events.
        if not publish:
            return entry
        entry_dict = log_entry.model_dump(mode="json")
        self._enqueue_log_append(user_id, entry_dict, generation)
        self._publish("log", {"user_id": truncate_text(user_id, 128),
                              "entry": entry_dict})
        return entry

    async def _redis_buffer(self, user_id: str, entry: dict):
        from utils.cache import buffer_log
        await buffer_log(user_id, entry)

    def flush_logs(self, user_id: str, force: bool = False):
        """Flush (discard) cached logs for a user.

        If *force* is False the buffer is only cleared when it contains
        no error-level entries.  When *force* is True the buffer is
        cleared unconditionally (manual clear by the user).
        """
        if user_id not in self.log_buffers:
            return
        if force:
            self.log_buffers[user_id] = []
            self._log_sequences[user_id] = []
            self._has_errors[user_id] = False
            # Clear Redis buffer too
            try:
                self.schedule(self._redis_clear(user_id))
            except RuntimeError:
                pass
            return
        # Auto-flush: skip if the buffer contains errors
        if self._has_errors.get(user_id, False):
            return
        self.log_buffers[user_id] = []
        self._log_sequences[user_id] = []

    async def _redis_clear(self, user_id: str):
        from utils.cache import clear_log_buffer
        await clear_log_buffer(user_id)

    def periodic_flush_all(self):
        """Auto-flush local buffers only when durable Redis storage is unavailable."""
        if _active_redis() is not None:
            return
        for uid in list(self.log_buffers.keys()):
            self.flush_logs(uid, force=False)


# Global connection manager
manager = ConnectionManager()

# User registrations: user_id -> UserRegistration
user_registrations: Dict[str, UserRegistration] = {}

# Ownership mapping: service user_id -> auth username of creator
_registration_owners: Dict[str, str] = {}

# Repository info: user_id -> RepositoryInfo
user_repos: Dict[str, RepositoryInfo] = {}

# Registration state and checkout maintenance state (H7).
_registration_state_lock: Optional[asyncio.Lock] = None
_checkout_local_locks: Dict[str, dict] = {}
_checkout_holder_tasks: set = set()
_checkout_attach_requests: Dict[str, UserRegistration] = {}
_checkout_attachment_tasks: Dict[str, asyncio.Task] = {}
_checkout_attach_failures: Dict[str, dict] = {}
_CHECKOUT_DEFERRED = object()


def _registration_lock() -> asyncio.Lock:
    global _registration_state_lock
    if _registration_state_lock is None:
        _registration_state_lock = asyncio.Lock()
    return _registration_state_lock


class _CheckoutAttachOutcome:
    __slots__ = ('status', 'info')

    def __init__(self, status: str, info: Optional[RepositoryInfo] = None):
        self.status = status
        self.info = info


# Both publication routes run on the same application event loop.
_publishing_reports: set[str] = set()
_publishing_claim_owners: Dict[str, str] = {}


def _local_claim_add(report_id: str, owner: Optional[str]):
    if not report_id:
        return
    _publishing_reports.add(report_id)
    if owner:
        _publishing_claim_owners[report_id] = owner


def _local_claim_remove(report_id: str, owner: Optional[str] = None):
    if not report_id:
        return
    if report_id not in _publishing_reports:
        if report_id in _publishing_claim_owners and (
                owner is None or _publishing_claim_owners.get(report_id) == owner):
            _publishing_claim_owners.pop(report_id, None)
        return
    current = _publishing_claim_owners.get(report_id)
    if owner is None or current is None or current == owner:
        _publishing_reports.discard(report_id)
        _publishing_claim_owners.pop(report_id, None)


def _local_claim_conflict(report_id: str, owner: Optional[str]) -> bool:
    if report_id not in _publishing_reports:
        if report_id in _publishing_claim_owners:
            _publishing_claim_owners.pop(report_id, None)
        return False
    current = _publishing_claim_owners.get(report_id)
    return not (owner and current == owner)

# Persistent registration storage via token_store (DB-backed)


def _save_registration(reg: UserRegistration, owner: str = ""):
    """Persist a single user registration to the token store."""
    get_token_store().save_registration(
        user_id=reg.user_id,
        email=reg.email,
        repo_url=reg.repo_url,
        repo_token=reg.repo_token,
        base_branch=reg.base_branch,
        notification_email=reg.notification_email,
        owner=owner,
        created_at=reg.created_at.isoformat(),
    )


def _create_registration(reg: UserRegistration, owner: str = "") -> bool:
    """Authoritative insert-only create across workers."""
    return bool(get_token_store().create_registration(
        user_id=reg.user_id,
        email=reg.email,
        repo_url=reg.repo_url,
        repo_token=reg.repo_token,
        base_branch=reg.base_branch,
        notification_email=reg.notification_email,
        owner=owner,
        created_at=reg.created_at.isoformat(),
    ))


def _publish_registration_event(action: str, user_id: str):
    manager._publish(REGISTRATION_EVENT_KIND, {'action': action, 'user_id': user_id})


def _load_registrations():
    """Load persisted user registrations from token store."""
    token_store = get_token_store()
    db_regs = token_store.get_all_registrations()
    user_registrations.clear()
    _registration_owners.clear()
    user_repos.clear()
    # Analysis, dashboard status and Git operations share one checkout per ID.
    get_github_service().repos = user_repos
    for uid, info in db_regs.items():
        info = dict(info)
        _registration_owners[uid] = info.pop("owner", "") or ""
        # Normalize datetime strings that Pydantic can't parse (e.g. '+00' → '+00:00')
        if "created_at" in info and isinstance(info["created_at"], str):
            info["created_at"] = _fix_datetime_str(info["created_at"])
        user_registrations[uid] = UserRegistration(**info)
    logger.info(f"Loaded {len(db_regs)} registrations from token store")


def _normalize_stored_registration(user_id: str, info: dict):
    info = dict(info)
    owner = info.pop("owner", "") or ""
    if "created_at" in info and isinstance(info["created_at"], str):
        info["created_at"] = _fix_datetime_str(info["created_at"])
    return UserRegistration(**info), owner


def _registration_metadata_only(old: UserRegistration, new: UserRegistration,
                                old_owner: str, new_owner: str) -> bool:
    """True only for token/email/notification/owner-only updates to the same lifecycle."""
    if old is None or new is None:
        return False
    before = old.model_dump()
    after = new.model_dump()
    if set(before) != set(after):
        return False
    allowed = {'repo_token', 'access_token', 'email', 'notification_email'}
    for key in before:
        if key in allowed:
            continue
        if before[key] != after[key]:
            return False
    return True


async def _close_service_socket(socket) -> None:
    if socket is None:
        return
    try:
        await socket.close()
    except Exception:
        pass


def _clear_local_registration_extras_locked(user_id: str) -> Optional[WebSocket]:
    closure_task = _checkout_attachment_tasks.pop(user_id, None)
    if closure_task is not None and not closure_task.done():
        closure_task.cancel()
    _checkout_attach_requests.pop(user_id, None)
    _checkout_attach_failures.pop(user_id, None)
    manager.log_buffers.pop(user_id, None)
    manager._has_errors.pop(user_id, None)
    manager._log_sequences.pop(user_id, None)
    return manager.websockets.get(user_id)


def _remove_local_registration_locked(user_id: str):
    """Synchronously remove local row/maps and capture the old service socket."""
    changed = False
    if user_id in user_registrations:
        user_registrations.pop(user_id, None)
        changed = True
    if user_id in _registration_owners:
        _registration_owners.pop(user_id, None)
        changed = True
    if user_id in user_repos:
        user_repos.pop(user_id, None)
        changed = True
    if user_id in manager.log_buffers or user_id in manager._has_errors:
        changed = True
    had_task = user_id in _checkout_attachment_tasks or user_id in _checkout_attach_requests
    had_failure = user_id in _checkout_attach_failures
    socket = _clear_local_registration_extras_locked(user_id)
    if had_task or had_failure or socket is not None:
        changed = True
    if changed:
        try:
            from database.incident_store import get_incident_store
            get_incident_store().delete_for_service(user_id)
        except Exception as exc:
            logger.warning("Incident cleanup failed for %s: %s",
                           truncate_text(user_id, 128), type(exc).__name__)
    return changed, socket


def _apply_registration_locked(user_id: str, info: dict):
    """Apply authoritative stored row; returns (changed, socket, schedule, registration, clear_logs)."""
    candidate, owner = _normalize_stored_registration(user_id, info)
    old = user_registrations.get(user_id)
    old_owner = _registration_owners.get(user_id, '')
    if old is not None and old.model_dump() == candidate.model_dump() and old_owner == owner:
        return False, None, False, old, False
    preserve = _registration_metadata_only(old, candidate, old_owner, owner)
    socket = None
    user_registrations[user_id] = candidate
    _registration_owners[user_id] = owner
    _checkout_attach_failures.pop(user_id, None)
    if not preserve:
        user_repos.pop(user_id, None)
        socket = _clear_local_registration_extras_locked(user_id)
    should_schedule = user_id not in user_repos
    return True, socket, should_schedule, candidate, (not preserve)


async def _sync_registration_from_store_detailed(user_id: str):
    """Apply shared-store state; returns (changed, socket, clear_local_logs)."""
    async with _registration_lock():
        info = get_token_store().get_registration(user_id)
        if info is None:
            changed, socket = _remove_local_registration_locked(user_id)
            new_registration = None
            should_schedule = False
            clear_logs = True
        else:
            try:
                changed, socket, should_schedule, new_registration, clear_logs = (
                    _apply_registration_locked(user_id, info))
            except Exception as exc:
                logger.warning("Stored registration validation failed for %s: %s",
                               user_id, type(exc).__name__)
                return False, None, False
    if should_schedule and new_registration is not None:
        if user_registrations.get(user_id) is new_registration:
            _schedule_checkout_attach(new_registration)
    return changed, socket, clear_logs


async def _sync_registration_from_store(user_id: str):
    """Apply authoritative shared-store state for one ID; returns (changed, socket)."""
    changed, socket, _clear_logs = await _sync_registration_from_store_detailed(user_id)
    return changed, socket


async def _reconcile_registrations(*, attach_checkout: bool = True):
    """Converge local registrations with the shared store snapshot."""
    async with _registration_lock():
        try:
            snapshot = get_token_store().get_all_registrations()
        except Exception as exc:
            logger.warning("Registration reconciliation failed: %s", type(exc).__name__)
            return
        captured = []
        schedules = []
        clear_local = []
        for uid, info in snapshot.items():
            try:
                changed, socket, should_schedule, new_registration, clear_logs = (
                    _apply_registration_locked(uid, info))
            except Exception as exc:
                logger.warning("Stored registration validation failed for %s: %s",
                               uid, type(exc).__name__)
                continue
            if socket is not None:
                captured.append((uid, socket))
            if clear_logs:
                clear_local.append(uid)
            if should_schedule and attach_checkout and new_registration is not None:
                schedules.append(new_registration)
        for uid in list(user_registrations.keys()):
            if uid not in snapshot:
                _changed, socket = _remove_local_registration_locked(uid)
                if socket is not None:
                    captured.append((uid, socket))
                clear_local.append(uid)
        if attach_checkout:
            for uid, registration in list(user_registrations.items()):
                if uid in snapshot and uid not in user_repos:
                    if registration not in schedules:
                        schedules.append(registration)
    for uid, socket in captured:
        manager.disconnect(uid, socket)
    if captured:
        await asyncio.gather(
            *(_close_service_socket(socket) for _uid, socket in captured),
            return_exceptions=True)
    for uid in dict.fromkeys(clear_local):
        manager.clear_local_service_logs(uid)
    if attach_checkout:
        for registration in schedules:
            if user_registrations.get(registration.user_id) is registration:
                _schedule_checkout_attach(registration)


async def _registration_sync_loop():
    while True:
        try:
            await asyncio.sleep(max(0.001, float(REGISTRATION_SYNC_SECONDS)))
            await _reconcile_registrations()
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
            logger.warning("Registration sync iteration cancelled")
        except Exception as exc:
            logger.warning("Registration sync failed: %s", type(exc).__name__)


def _checkout_local_entry(registry: Dict[str, dict], user_id: str) -> dict:
    entry = registry.get(user_id)
    if entry is None:
        entry = {'lock': asyncio.Lock(), 'refs': 0, 'poisoned': False}
        registry[user_id] = entry
    return entry


def _start_checkout_renewal(redis, key: str, owner: str, user_id: str):
    async def _renew_loop():
        while True:
            await asyncio.sleep(max(0.001, float(CHECKOUT_RENEW_SECONDS)))
            try:
                renewed = await renew_lock(redis, key, owner, ttl=CHECKOUT_LOCK_TTL)
            except Exception as exc:
                logger.warning("Checkout lock renewal failed for %s: %s",
                               user_id, type(exc).__name__)
                return
            if not renewed:
                logger.warning("Checkout lock renewal lost for %s", user_id)
                return
    return asyncio.create_task(_renew_loop())


@asynccontextmanager
async def _checkout_lock(user_id: str, *, local_locks: Optional[Dict[str, dict]] = None):
    registry = _checkout_local_locks if local_locks is None else local_locks
    entry = _checkout_local_entry(registry, user_id)
    if entry.get('poisoned'):
        yield False
        return
    entry['refs'] = int(entry.get('refs', 0)) + 1
    local_acquired = False
    redis_held = False
    redis = None
    key = None
    owner = None
    renewal_task = None
    skip_redis_release = False
    try:
        try:
            await asyncio.wait_for(entry['lock'].acquire(),
                                   timeout=max(0.001, float(CHECKOUT_LOCK_WAIT_SECONDS)))
        except asyncio.TimeoutError:
            yield False
            return
        local_acquired = True
        if entry.get('poisoned'):
            yield False
            return
        redis = _active_redis()
        if redis is None:
            if config.workers > 1:
                logger.warning("Checkout lock unavailable for %s: Redis required", user_id)
                yield False
                return
            try:
                yield True
            except asyncio.CancelledError:
                entry['poisoned'] = True
                skip_redis_release = True
                raise
            return
        owner = f"{WORKER_ORIGIN}:{uuid4().hex}"
        key = f"{CHECKOUT_LOCK_PREFIX}{user_id}"
        deadline = asyncio.get_running_loop().time() + max(0.0, float(CHECKOUT_LOCK_WAIT_SECONDS))
        while True:
            try:
                acquired = await acquire_lock(redis, key, owner, ttl=CHECKOUT_LOCK_TTL)
            except Exception as exc:
                if config.workers > 1:
                    logger.warning("Checkout lock unavailable for %s: %s",
                                   user_id, type(exc).__name__)
                    yield False
                    return
                logger.warning("Checkout lock unavailable for %s: %s; using local lock only",
                               user_id, type(exc).__name__)
                try:
                    yield True
                except asyncio.CancelledError:
                    entry['poisoned'] = True
                    skip_redis_release = True
                    raise
                return
            if acquired:
                redis_held = True
                break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                yield False
                return
            await asyncio.sleep(min(max(0.001, float(CHECKOUT_LOCK_POLL_SECONDS)), remaining))
        renewal_task = _start_checkout_renewal(redis, key, owner, user_id)
        try:
            yield True
        except asyncio.CancelledError:
            entry['poisoned'] = True
            skip_redis_release = True
            raise
    finally:
        if renewal_task is not None:
            if not renewal_task.done():
                renewal_task.cancel()
            try:
                await renewal_task
            except (asyncio.CancelledError, Exception):
                pass
        if redis is not None and redis_held and not skip_redis_release:
            try:
                await release_lock(redis, key, owner)
            except Exception as exc:
                logger.warning("Checkout lock release failed for %s: %s",
                               user_id, type(exc).__name__)
        if local_acquired:
            try:
                entry['lock'].release()
            except RuntimeError:
                pass
        entry['refs'] = max(0, int(entry.get('refs', 0)) - 1)
        if entry['refs'] == 0 and not entry.get('poisoned'):
            if registry.get(user_id) is entry:
                registry.pop(user_id, None)


async def _checkout_holder(user_id: str, operation, local_locks):
    async with _checkout_lock(user_id, local_locks=local_locks) as acquired:
        if not acquired:
            return _CHECKOUT_DEFERRED
        return await operation()


def _checkout_holder_done(task: asyncio.Task):
    _checkout_holder_tasks.discard(task)
    if not task.cancelled():
        try:
            task.exception()
        except Exception:
            pass


async def _run_checkout_operation(user_id: str, operation, *,
                                  local_locks: Optional[Dict[str, dict]] = None):
    holder = asyncio.create_task(_checkout_holder(user_id, operation, local_locks))
    _checkout_holder_tasks.add(holder)
    holder.add_done_callback(_checkout_holder_done)
    return await asyncio.shield(holder)


def _current_checkout_failure(user_id: str, registration: UserRegistration):
    rec = _checkout_attach_failures.get(user_id)
    if rec and rec.get('registration') is registration:
        return rec
    return None


def _record_checkout_failure(user_id: str, registration: UserRegistration):
    if user_registrations.get(user_id) is not registration:
        return
    rec = _checkout_attach_failures.get(user_id)
    if rec and rec.get('registration') is registration:
        attempts = int(rec.get('attempts', 0)) + 1
    else:
        attempts = 1
    delay = 0.0
    if attempts < CHECKOUT_ATTACH_MAX_ATTEMPTS:
        delays = tuple(CHECKOUT_ATTACH_RETRY_DELAYS) or (0.0,)
        delay = max(0.0, float(delays[min(attempts - 1, len(delays) - 1)]))
    try:
        next_at = asyncio.get_running_loop().time() + delay
    except RuntimeError:
        next_at = 0.0
    _checkout_attach_failures[user_id] = {
        'registration': registration, 'attempts': attempts, 'next_at': next_at}


async def _try_attach_registered_checkout(registration: UserRegistration, *,
                                          local_locks: Optional[Dict[str, dict]] = None):
    uid = registration.user_id
    if user_registrations.get(uid) is not registration:
        return _CheckoutAttachOutcome('skipped_identity')
    existing = user_repos.get(uid)
    if existing is not None:
        _checkout_attach_failures.pop(uid, None)
        return _CheckoutAttachOutcome('existing', existing)

    async def operation():
        if user_registrations.get(uid) is not registration:
            return _CheckoutAttachOutcome('skipped_identity')
        try:
            info = await get_github_service().prepare_checkout(registration)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Checkout attach failed for %s: %s", uid, type(exc).__name__)
            info = None
        if user_registrations.get(uid) is not registration:
            return _CheckoutAttachOutcome('skipped_identity')
        if info:
            user_repos[uid] = info
            rec = _checkout_attach_failures.get(uid)
            if rec and rec.get('registration') is registration:
                _checkout_attach_failures.pop(uid, None)
            return _CheckoutAttachOutcome('attached', info)
        _record_checkout_failure(uid, registration)
        return _CheckoutAttachOutcome('failed')

    result = await _run_checkout_operation(uid, operation, local_locks=local_locks)
    if result is _CHECKOUT_DEFERRED:
        return _CheckoutAttachOutcome('deferred')
    return result


async def _attach_registered_checkout(registration: UserRegistration, *,
                                      local_locks: Optional[Dict[str, dict]] = None
                                      ) -> Optional[RepositoryInfo]:
    outcome = await _try_attach_registered_checkout(registration, local_locks=local_locks)
    return outcome.info if outcome.status in ('attached', 'existing') else None


async def _initial_checkout_attach(registration: UserRegistration, *, broadcast: bool = False,
                                   local_locks: Optional[Dict[str, dict]] = None
                                   ) -> Optional[RepositoryInfo]:
    uid = registration.user_id
    try:
        outcome = await _try_attach_registered_checkout(registration, local_locks=local_locks)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Checkout attach failed for %s: %s", uid, type(exc).__name__)
        _record_checkout_failure(uid, registration)
        return None
    if outcome.status in ('attached', 'existing'):
        if broadcast and outcome.status == 'attached' and outcome.info is not None:
            try:
                await manager.broadcast_dashboard({
                    "type": "connection",
                    "message": f"Repository cloned for {uid}",
                    "user_id": uid,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
            except Exception:
                pass
        return outcome.info
    if outcome.status in ('deferred', 'failed'):
        _schedule_checkout_attach(registration, local_locks=local_locks)
    return None


def _checkout_attachment_task_done(user_id: str, task: asyncio.Task):
    if _checkout_attachment_tasks.get(user_id) is task:
        _checkout_attachment_tasks.pop(user_id, None)
    if not task.cancelled():
        try:
            task.exception()
        except Exception:
            pass


async def _checkout_attachment_worker(user_id: str,
                                      local_locks: Optional[Dict[str, dict]] = None):
    try:
        while True:
            registration = _checkout_attach_requests.pop(user_id, None)
            if registration is None:
                break
            if user_registrations.get(user_id) is not registration:
                continue
            if user_id in user_repos:
                _checkout_attach_failures.pop(user_id, None)
                continue
            rec = _current_checkout_failure(user_id, registration)
            if rec is not None:
                if int(rec.get('attempts', 0)) >= CHECKOUT_ATTACH_MAX_ATTEMPTS:
                    continue
                due = float(rec.get('next_at', 0.0)) - asyncio.get_running_loop().time()
                if due > 0:
                    await asyncio.sleep(due)
                latest = _checkout_attach_requests.pop(user_id, None)
                if latest is not None and user_registrations.get(user_id) is latest:
                    registration = latest
                    rec = _current_checkout_failure(user_id, registration)
                    if rec is not None and int(rec.get('attempts', 0)) >= CHECKOUT_ATTACH_MAX_ATTEMPTS:
                        continue
                if user_registrations.get(user_id) is not registration or user_id in user_repos:
                    continue
            outcome = await _try_attach_registered_checkout(
                registration, local_locks=local_locks)
            if outcome.status == 'deferred':
                await asyncio.sleep(max(0.0, float(CHECKOUT_ATTACH_DEFER_SECONDS)))
                if user_registrations.get(user_id) is registration and user_id not in user_repos:
                    _checkout_attach_requests.setdefault(user_id, registration)
                continue
            if outcome.status == 'failed':
                rec = _current_checkout_failure(user_id, registration)
                if rec is not None and int(rec.get('attempts', 0)) < CHECKOUT_ATTACH_MAX_ATTEMPTS:
                    _checkout_attach_requests.setdefault(user_id, registration)
                continue
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Checkout attachment failed for %s: %s", user_id, type(exc).__name__)
    finally:
        me = asyncio.current_task()
        if _checkout_attachment_tasks.get(user_id) is me:
            _checkout_attachment_tasks.pop(user_id, None)


def _schedule_checkout_attach(registration: UserRegistration, *,
                              local_locks: Optional[Dict[str, dict]] = None):
    uid = registration.user_id
    if user_registrations.get(uid) is not registration:
        return None
    _checkout_attach_requests[uid] = registration
    task = _checkout_attachment_tasks.get(uid)
    if task is None or task.done():
        task = asyncio.create_task(_checkout_attachment_worker(uid, local_locks))
        _checkout_attachment_tasks[uid] = task
        task.add_done_callback(
            lambda done, user_id=uid: _checkout_attachment_task_done(user_id, done))
    return task


async def _pull_registered_checkout(registration: UserRegistration) -> bool:
    uid = registration.user_id
    if user_registrations.get(uid) is not registration:
        return False

    async def operation():
        if user_registrations.get(uid) is not registration:
            return False
        try:
            success = await get_github_service().pull_repository(
                uid, token=registration.repo_token)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Repository pull failed for %s: %s", uid, type(exc).__name__)
            return False
        return bool(success) and user_registrations.get(uid) is registration

    result = await _run_checkout_operation(uid, operation)
    if result is _CHECKOUT_DEFERRED:
        return False
    return bool(result)


def _publication_target(registration: UserRegistration) -> str:
    """Bind stored proposals to a destination without copying the URL into reports."""
    target = json.dumps([registration.repo_url, registration.base_branch])
    return hashlib.sha256(target.encode()).hexdigest()


_SERVICE_ID_JOB_RE = re.compile(r'^[\w-][\w.-]{0,127}$')
_TARGET_HASH_RE = re.compile(r'^[0-9a-f]{64}$')
_ACTIONABLE_LEVELS = frozenset({'ERROR', 'FATAL', 'CRITICAL'})
_REVIEW_PR_STRING_BOUNDS = {
    'pr_id': 256, 'title': 500, 'description': 10000,
    'source_branch': 255, 'target_branch': 255, 'author': 256,
    'repo_url': 2048,
}


def _job_registration_target(registration: UserRegistration) -> str:
    target = json.dumps([
        registration.user_id, registration.repo_url,
        registration.base_branch, registration.created_at.isoformat(),
    ], ensure_ascii=True, separators=(',', ':'), sort_keys=True)
    return hashlib.sha256(target.encode('utf-8')).hexdigest()


def _job_report_id(job) -> str:
    return hashlib.sha256(str(job.job_id).encode('utf-8')).hexdigest()[:12]


def _registration_skip_reason(user_id: str, captured_registration) -> str:
    current = user_registrations.get(user_id)
    if captured_registration is None:
        return '' if current is None else 'registration_changed'
    if current is None:
        return 'registration_changed'
    if current is not captured_registration:
        if _job_registration_target(current) == _job_registration_target(captured_registration):
            return 'registration_replaced'
        return 'registration_changed'
    return ''


def _existing_job_report(job, user_id: str, expected_type: str):
    record = get_report_store().get(_job_report_id(job))
    if record is None:
        return None
    if record.user_id != user_id or record.report_type != expected_type:
        raise JobError('Report ID conflict', retryable=False)
    return record


def _bounded_entry_copy(user_id: str, entry: LogEntry) -> LogEntry:
    limit = config.max_log_message_bytes
    entry_limit = config.max_ws_message_bytes
    bound = entry.model_copy()
    bound.user_id = truncate_text(user_id, 128)
    for field in ("message", "source", "source_file", "stack_trace", "raw_line",
                  "api_endpoint", "http_method"):
        value = getattr(bound, field, None)
        setattr(bound, field, truncate_text(value, limit))
    try:
        bound.line_number = min(1_000_000_000, max(0, int(bound.line_number or 0)))
    except (TypeError, ValueError):
        bound.line_number = 0
    try:
        bound.response_status = min(999, max(0, int(bound.response_status or 0)))
    except (TypeError, ValueError):
        bound.response_status = 0
    for field in ("payload", "metadata"):
        value = getattr(bound, field, None)
        if value is not None:
            try:
                encoded = json.dumps(value, ensure_ascii=False, default=str,
                                     separators=(",", ":")).encode("utf-8")
                if len(encoded) > limit:
                    setattr(bound, field, {"truncated": True})
            except Exception:
                setattr(bound, field, {"truncated": True})
    try:
        encoded = json.dumps(bound.model_dump(mode="json"), ensure_ascii=False,
                             default=str).encode("utf-8")
        if len(encoded) > entry_limit:
            minimal = LogEntry(
                level=bound.level, user_id=truncate_text(bound.user_id, 128),
                timestamp=bound.timestamp,
                message=truncate_text(bound.message, max(0, entry_limit - 512)),
            )
            encoded = json.dumps(minimal.model_dump(mode="json"), ensure_ascii=False,
                                 default=str).encode("utf-8")
            if len(encoded) > entry_limit:
                minimal.message = truncate_text(minimal.message, max(0, entry_limit // 2))
                encoded = json.dumps(minimal.model_dump(mode="json"), ensure_ascii=False,
                                     default=str).encode("utf-8")
            if len(encoded) > entry_limit:
                minimal.message = ""
            bound = minimal
    except Exception:
        bound = LogEntry(level=entry.level, user_id=truncate_text(user_id, 128),
                         message=truncate_text(entry.message, min(limit, entry_limit // 2)))
    return bound


def _normalize_job_payload(kind: str, payload, *, truncate: bool) -> dict:
    """Validate/normalize a non-publication job payload (strict on stored reads)."""
    def bad():
        raise ValueError('Invalid job payload')

    if isinstance(payload, dict) and isinstance(kind, str) and not truncate:
        try:
            raw_encoded = json.dumps(
                payload, ensure_ascii=True, separators=(',', ':'),
                sort_keys=True).encode('utf-8')
        except (TypeError, ValueError):
            bad()
        if len(raw_encoded) > int(config.max_request_bytes):
            raise ValueError('Job payload exceeds limits')

    def text_field(data, key, max_len, *, allow_empty=True, optional=False,
                   default="", truncate_overlong=True, missing_ok=False):
        if key not in data:
            if optional or missing_ok:
                return default
            bad()
        value = data.get(key)
        if optional and not isinstance(value, str):
            if truncate:
                return default
            bad()
        if not isinstance(value, str):
            bad()
        if len(value) > max_len:
            if truncate and truncate_overlong:
                value = value[:max_len]
            else:
                bad()
        if not allow_empty and not value.strip():
            bad()
        return value

    if not isinstance(payload, dict) or not isinstance(kind, str):
        bad()
    user_id = payload.get('user_id')
    if not isinstance(user_id, str) or not _SERVICE_ID_JOB_RE.fullmatch(user_id):
        bad()
    if 'registration_target' not in payload:
        bad()
    target = payload.get('registration_target')
    if not isinstance(target, str):
        bad()
    if kind == ANALYSIS_JOB_KIND:
        if target != '' and not _TARGET_HASH_RE.fullmatch(target):
            bad()
    elif not _TARGET_HASH_RE.fullmatch(target):
        bad()

    normalized = {'user_id': user_id, 'registration_target': target}
    if kind == ANALYSIS_JOB_KIND:
        raw = payload.get('log_entry')
        if not isinstance(raw, dict):
            bad()
        try:
            if truncate:
                entry = _bounded_entry_copy(user_id, LogEntry.model_validate(raw))
            else:
                entry = LogEntry.model_validate(raw)
        except Exception:
            bad()
        if not truncate:
            if entry.user_id != user_id:
                bad()
            limit = config.max_log_message_bytes
            entry_limit = config.max_ws_message_bytes
            for field in ("message", "source", "source_file", "stack_trace", "raw_line",
                          "api_endpoint", "http_method"):
                value = getattr(entry, field, None)
                if value is not None and len(str(value).encode('utf-8')) > limit:
                    bad()
            for field in ("payload", "metadata"):
                value = getattr(entry, field, None)
                if value is not None:
                    encoded = json.dumps(value, ensure_ascii=False, default=str,
                                         separators=(",", ":")).encode("utf-8")
                    if len(encoded) > limit:
                        bad()
            if entry.line_number is not None and not 0 <= entry.line_number <= 1_000_000_000:
                bad()
            if entry.response_status is not None and not 0 <= entry.response_status <= 999:
                bad()
            try:
                encoded = json.dumps(entry.model_dump(mode='json'), ensure_ascii=False,
                                     default=str).encode('utf-8')
            except Exception:
                bad()
            if len(encoded) > entry_limit:
                bad()
        else:
            entry.user_id = user_id
        level_value = getattr(entry.level, 'value', entry.level)
        if not isinstance(level_value, str) or level_value.upper() not in _ACTIONABLE_LEVELS:
            bad()
        normalized['log_entry'] = entry.model_dump(mode='json')
        metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
        trace_id = payload.get('trace_id', metadata.get('trace_id'))
        if (isinstance(trace_id, str) and len(trace_id) == 32
                and re.fullmatch(r'[0-9a-fA-F]{32}', trace_id)):
            normalized['trace_id'] = trace_id.lower()
        request_id = payload.get('request_id', metadata.get('request_id'))
        if (isinstance(request_id, str) and len(request_id) <= 128
                and re.fullmatch(r'[A-Za-z0-9._:-]+', request_id)):
            normalized['request_id'] = request_id
    elif kind == REVIEW_BRANCH_JOB_KIND:
        normalized['branch'] = text_field(
            payload, 'branch', 255, allow_empty=False, truncate_overlong=False)
        normalized['base_branch'] = text_field(
            payload, 'base_branch', 255, allow_empty=False, truncate_overlong=False)
    elif kind == REVIEW_PR_JOB_KIND:
        pr = payload.get('pr')
        if not isinstance(pr, dict):
            bad()
        norm_pr = {}
        for key, bound in _REVIEW_PR_STRING_BOUNDS.items():
            missing_ok = key in ('description', 'repo_url')
            norm_pr[key] = text_field(
                pr, key, bound, optional=False, missing_ok=missing_ok,
                truncate_overlong=True)
        if 'created_at' not in pr or pr.get('created_at') is None:
            if not truncate:
                bad()
            norm_pr['created_at'] = datetime.now(timezone.utc).isoformat()
        else:
            created_at = text_field(pr, 'created_at', 64)
            norm_pr['created_at'] = created_at
        pr_number = pr.get('pr_number')
        if (not isinstance(pr_number, int) or isinstance(pr_number, bool)
                or not 0 <= pr_number <= 2**63 - 1):
            bad()
        norm_pr['pr_number'] = pr_number
        for key in ('files_changed', 'additions', 'deletions'):
            value = pr.get(key, 0)
            if truncate:
                if not isinstance(value, int) or isinstance(value, bool):
                    value = 0
                value = max(0, value)
            elif (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                bad()
            norm_pr[key] = value
        try:
            validated = PRInfo.model_validate(norm_pr)
        except Exception:
            bad()
        normalized['pr'] = validated.model_dump(mode='json')
    elif kind == REVIEW_COMMIT_JOB_KIND:
        normalized['repo_url'] = text_field(
            payload, 'repo_url', 2048, allow_empty=False, truncate_overlong=False)
        normalized['ref'] = text_field(
            payload, 'ref', 2048, allow_empty=False, truncate_overlong=False)
        normalized['commit_sha'] = text_field(
            payload, 'commit_sha', 128, allow_empty=False, truncate_overlong=False)
        normalized['commit_message'] = text_field(
            payload, 'commit_message', 10000, truncate_overlong=True)
        normalized['before_sha'] = text_field(
            payload, 'before_sha', 128, optional=True, truncate_overlong=True)
        normalized['author'] = text_field(
            payload, 'author', 2048, optional=True, truncate_overlong=True)
    elif kind == CHECKOUT_ATTACH_JOB_KIND:
        reason = payload.get('reason')
        if reason not in ('register', 'sync', 'attach'):
            bad()
        broadcast = payload.get('broadcast')
        if not isinstance(broadcast, bool):
            bad()
        normalized['reason'] = reason
        normalized['broadcast'] = broadcast
    elif kind == CHECKOUT_PULL_JOB_KIND:
        reason = payload.get('reason')
        if reason not in ('sync', 'periodic'):
            bad()
        normalized['reason'] = reason
    else:
        bad()

    try:
        encoded = json.dumps(normalized, ensure_ascii=True, separators=(',', ':'),
                             sort_keys=True).encode('utf-8')
    except (TypeError, ValueError):
        bad()
    if len(encoded) > int(config.max_request_bytes):
        raise ValueError('Job payload exceeds limits')
    return normalized


def _normalize_stored_job_payload(kind: str, payload) -> dict:
    try:
        return _normalize_job_payload(kind, payload, truncate=False)
    except ValueError as exc:
        message = str(exc)
        if message not in ('Invalid job payload', 'Job payload exceeds limits'):
            message = 'Invalid job payload'
        raise JobError(message, retryable=False) from None


def _job_retry_delays(kind: str):
    if kind in (CHECKOUT_ATTACH_JOB_KIND, CHECKOUT_PULL_JOB_KIND):
        return CHECKOUT_ATTACH_RETRY_DELAYS
    return JOB_RETRY_DELAYS


def _job_max_attempts(kind: str) -> int:
    if kind in (CHECKOUT_ATTACH_JOB_KIND, CHECKOUT_PULL_JOB_KIND):
        return CHECKOUT_ATTACH_MAX_ATTEMPTS
    return JOB_MAX_ATTEMPTS


def _job_subject_id(kind: str, payload: dict) -> str:
    if kind == REVIEW_BRANCH_JOB_KIND:
        return hashlib.sha256(str(payload.get('branch', '')).encode('utf-8')).hexdigest()[:16]
    if kind == REVIEW_COMMIT_JOB_KIND:
        return hashlib.sha256(str(payload.get('commit_sha', '')).encode('utf-8')).hexdigest()[:16]
    if kind == REVIEW_PR_JOB_KIND:
        pr = payload.get('pr', {})
        return str(pr.get('pr_number', '')) if isinstance(pr, dict) else ''
    return ''


def _new_job_owner() -> str:
    return f"{WORKER_ORIGIN}:{uuid4().hex}"


def _job_claim_matches(job, claim_owner: str) -> bool:
    return (job is not None and job.status == 'running'
            and job.lease_owner == claim_owner)


def _schedule_claimed_job(background_tasks, job, claim_owner: str):
    if not _job_claim_matches(job, claim_owner):
        return
    attempted = [False]
    background_tasks.add_task(_run_claimed_job, job.job_id, claim_owner, attempted)


def _cancel_claimed_jobs(claimed):
    if not claimed:
        return
    try:
        store = get_job_store()
    except Exception:
        return
    for job_id, claim_owner in claimed:
        try:
            store.cancel(job_id, claim_owner)
        except Exception:
            pass


def _job_payload_error_detail(exc: Exception) -> str:
    message = str(exc)
    if message in ('Invalid job payload', 'Job payload exceeds limits'):
        return message
    return 'Invalid job payload'


def _publication_blocker(record) -> str:
    if record.fix_status == 'pushed' or not (record.proposals_count or record.proposals_json):
        return ''
    registration = user_registrations.get(record.user_id)
    if not registration:
        return 'This service is no longer registered. Check the service ID in Integration.'
    if not record.publication_target:
        return 'This report has no recorded checkout. Analyze the error again with the repository ready.'
    if record.publication_target != _publication_target(registration):
        return 'The repository or base branch changed. Analyze the error again for the current registration.'
    return ''


def _stored_proposals(record) -> list:
    try:
        proposals = json.loads(record.proposals_json or '[]')
    except json.JSONDecodeError:
        return []
    return proposals if isinstance(proposals, list) else []


# ============================================================================
# Error Analysis Pipeline
# ============================================================================

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _fix_datetime_str(s: str) -> str:
    """Fix datetime strings from DB that Pydantic can't parse."""
    import re as _re
    # Fix short timezone offset like '+00' → '+00:00'
    s = _re.sub(r'([+-]\d{2})$', r'\1:00', s)
    # Fix timezone after fractional seconds like '+00:00' without colon in tz
    s = _re.sub(r'([+-])(\d{2})$', r'\1\2:00', s)
    return s


def _is_absolute_path_any_os(path: str) -> bool:
    """Return True for absolute paths on Unix and Windows formats."""
    if not path:
        return False
    p = path.replace("\\", "/")
    return p.startswith("/") or p.startswith("//") or bool(_WINDOWS_DRIVE_RE.match(path))


def _is_repo_relative_file(source_file: str, repo_path: str) -> bool:
    """Check whether source_file points to a real file inside repo_path."""
    if not source_file or source_file == "unknown" or _is_absolute_path_any_os(source_file):
        return False

    try:
        repo_root = Path(repo_path).resolve()
        candidate = repo_root / source_file
        return '..' not in Path(source_file).parts and candidate.resolve() == candidate and candidate.is_file()
    except Exception:
        return False


def _is_non_actionable_log(log_entry: LogEntry) -> bool:
    """Keep replication attempts and noisy framework requests out of analysis."""
    if LogAnalyzer.is_replication(log_entry):
        return True
    msg = (log_entry.message or "").lower()
    endpoint = (log_entry.api_endpoint or "").lower()
    source_file = (log_entry.source_file or "").lower()
    stack = (log_entry.stack_trace or "").lower()

    if "favicon.ico" in msg or endpoint.endswith("/favicon.ico") or "favicon.ico" in stack:
        return True
    if "robots.txt" in msg or endpoint.endswith("/robots.txt"):
        return True

    # Framework-level 404s are usually routing noise, not actionable repo bugs.
    if "404 not found" in msg and (
        "werkzeug/routing/map.py" in source_file
        or "werkzeug/routing/map.py" in stack
        or endpoint.endswith(".ico")
    ):
        return True

    return False

def _normalize_source_file(source_file: str, repo_path: str) -> str:
    """Use a repository-relative name or an exact local path only."""
    source = source_file.replace('\\', '/')
    if _is_absolute_path_any_os(source):
        try:
            source = Path(source).relative_to(Path(repo_path).resolve()).as_posix()
        except ValueError:
            return 'unknown'
    return source if _is_repo_relative_file(source, repo_path) else 'unknown'


def _build_call_chain(
    stack_trace: str,
    repo_path: str,
) -> list[tuple[str, int, str]]:
    """Parse a Python stack trace into a call chain: [(rel_file, line, func), ...].

    Returns frames in innermost-first order (the crash site is at index 0).
    Only frames that resolve to files inside *repo_path* are included.
    """
    frames: list[tuple[str, int, str]] = []
    if not stack_trace:
        return frames

    for m in re.finditer(
        r'File\s+["\']([^"\']+)["\']\s*,\s*line\s+(\d+)(?:\s*,\s*in\s+(\S+))?',
        stack_trace,
    ):
        abs_file, line_str, func_name = m.group(1), m.group(2), m.group(3) or ""
        abs_file = abs_file.replace("\\", "/")
        line_no = int(line_str)

        # Try to make it repo-relative using _normalize_source_file
        rel = _normalize_source_file(abs_file, repo_path)
        # Verify it actually exists in the repo
        if rel != 'unknown':
            frames.append((rel, line_no, func_name))

    # Stack traces list outermost first; reverse for innermost first
    frames.reverse()
    return frames


async def _analyze_if_current(user_id: str, log_entry: LogEntry, registration: Optional[UserRegistration]):
    # Starlette runs a batch sequentially, possibly long after it was queued.
    if user_registrations.get(user_id) is registration:
        await analyze_error(user_id, log_entry)


async def analyze_error(user_id: str, log_entry: LogEntry, *, report_id: Optional[str] = None):
    """
    Full error analysis pipeline:
    1. Parse error and extract details
    2. Build AST trace for error context
    3. Get AI root cause analysis
    4. Run multi-iteration confidence validation
    5. Generate fix proposal (if high confidence)
    6. Send email notification with AST trace
    """
    config = get_config()
    registration = user_registrations.get(user_id)
    
    logger.info("Starting analysis for user %s", user_id)
    
    try:
        # Get services
        log_analyzer = get_log_analyzer()
        ai_analyzer = get_ai_analyzer()
        email_service = get_email_service()

        # 1. Parse the error
        detected_error = log_analyzer.analyze_log(log_entry)
        
        if not detected_error:
            # Create basic detected error from log entry
            detected_error = DetectedError(
                error_type="UnknownError",
                message=log_entry.message,
                stack_trace=log_entry.stack_trace or "",
                source_file=log_entry.source_file or "unknown",
                line_number=log_entry.line_number or 0,
                severity=ErrorSeverity.MEDIUM,
                timestamp=log_entry.timestamp,
                api_endpoint=log_entry.api_endpoint,
                http_method=log_entry.http_method,
                original_payload=log_entry.payload,
            )
        
        logger.info("Detected error for user %s", user_id)

        # Normalize source_file to repo-relative path
        repo_info = user_repos.get(user_id)
        if repo_info and repo_info.local_path and detected_error.source_file:
            detected_error.source_file = _normalize_source_file(
                detected_error.source_file, str(repo_info.local_path)
            )
            logger.info("Normalized source file for user %s", user_id)

        # Compute repo_path early — used by AST trace AND AI tool-calling
        repo_path = str(repo_info.local_path) if repo_info and repo_info.local_path else ""

        # If the source file cannot be mapped to the cloned repo, skip auto-fixing.
        if repo_path and not _is_repo_relative_file(detected_error.source_file or "", repo_path):
            logger.info("Skipping analysis for non-repo source file for user %s", user_id)
            await manager.send_message(user_id, WebSocketMessage(
                type="error_ignored",
                user_id=user_id,
                payload={
                    "reason": "non_repo_source",
                    "source_file": detected_error.source_file or "unknown",
                    "message": "Error source is outside tracked repository; analysis skipped.",
                },
            ))
            return {'status': 'skipped', 'reason': 'non_repo_source'}

        # Broadcast to dashboard watchers
        manager.schedule(manager.broadcast_dashboard({
            "type": "error",
            "message": f"[{user_id}] {detected_error.error_type}: {detected_error.message[:120]}",
            "user_id": user_id,
        }))
        
        # 2. Build AST trace for error context (if possible)
        ast_trace = None
        
        if get_ast_trace_service and repo_path and detected_error.source_file and detected_error.source_file != "unknown":
            try:
                ast_trace_service = get_ast_trace_service()
                
                ast_trace = ast_trace_service.trace_error(
                    error_file=detected_error.source_file,
                    error_line=detected_error.line_number or 1,
                    repo_path=repo_path,
                    source_code=None,  # Will read from file
                )
                logger.info("AST trace built: %d nodes, %d references",
                            len(ast_trace.error_path), len(ast_trace.references))

                # Populate call chain from stack trace so rich context can use it
                if detected_error.stack_trace and repo_info and repo_info.local_path:
                    ast_trace.call_chain = _build_call_chain(
                        detected_error.stack_trace,
                        str(repo_info.local_path),
                    )
                    if ast_trace.call_chain:
                        logger.info("Call chain frames: %d", len(ast_trace.call_chain))

            except Exception as e:
                logger.warning("AST trace failed (continuing without it): %s", type(e).__name__)
                ast_trace = None
        
        # 3. Get root cause analysis from AI
        ast_context = None
        ast_trace_service = None
        
        if get_ast_trace_service:
            ast_trace_service = get_ast_trace_service()
        
        if ast_trace and ast_trace.main_ast and ast_trace_service:
            # Build AI context from AST trace
            try:
                ast_context = ast_trace_service.build_ai_context(
                    ast_trace,
                    repo_path=str(repo_info.local_path) if repo_info and repo_info.local_path else "",
                )
            except Exception as e:
                logger.warning("Failed to build AI context from AST trace: %s", type(e).__name__)
        
        # Chat history — shared between analysis and fix generation (saves tokens)
        conversation = []

        analysis = await ai_analyzer.analyze_error(
            error=detected_error,
            ast_context=ast_context,
            source_code=ast_trace.error_context_code if ast_trace else None,
            user_id=user_id,
            repo_path=repo_path,
            conversation=conversation,
        )
        if user_registrations.get(user_id) is not registration:
            return {'status': 'skipped',
                    'reason': _registration_skip_reason(user_id, registration) or 'registration_changed'}
        
        logger.info("AI analysis complete for user %s", user_id)

        # If AI pinpointed a different root-cause location, trace AST for that file too
        if analysis.error_pin_file and analysis.error_pin_line:
            logger.info("AI suggested a source location")
            if (get_ast_trace_service and ast_trace and _is_repo_relative_file(analysis.error_pin_file, repo_path)
                    and analysis.error_pin_file != detected_error.source_file):
                try:
                    pin_trace_svc = get_ast_trace_service()
                    pin_trace = pin_trace_svc.trace_error(
                        error_file=analysis.error_pin_file,
                        error_line=analysis.error_pin_line,
                        repo_path=repo_path,
                    )
                    # Attach the pin file AST alongside the main trace
                    if pin_trace and pin_trace.main_ast:
                        ast_trace.pin_file_ast = pin_trace
                        ast_trace.pin_file = analysis.error_pin_file
                        ast_trace.pin_line = analysis.error_pin_line
                        ast_trace.pin_reason = analysis.error_pin_reason
                except Exception as e:
                    logger.warning("Pin file AST trace failed: %s", type(e).__name__)

        # Broadcast analysis progress to dashboard
        manager.schedule(manager.broadcast_dashboard({
            "type": "analysis",
            "message": f"[{user_id}] Root cause: {analysis.root_cause[:120]} (confidence {analysis.confidence:.0%})",
            "user_id": user_id,
        }))
        
        # 4. Record whether any replay evidence was available.
        validation_result = await get_confidence_validator().validate_error(detected_error, analysis)
        if user_registrations.get(user_id) is not registration:
            return {'status': 'skipped',
                    'reason': _registration_skip_reason(user_id, registration) or 'registration_changed'}
        confidence_score = validation_result.confidence_score
        confidence_met = validation_result.confidence_met
        logger.info('Confidence validation completed for user %s', user_id)
        
        # 5. Generate proposals only above the confidence threshold.
        fix_proposals = []

        if confidence_met:
            fix_proposals = await ai_analyzer.generate_fix_proposals(
                error=detected_error,
                analysis=analysis,
                source_code=ast_trace.error_context_code if ast_trace else "",
                ast_context=ast_context,
                user_id=user_id,
                repo_path=repo_path,
                conversation=conversation,
            )
            if user_registrations.get(user_id) is not registration:
                return {'status': 'skipped',
                        'reason': _registration_skip_reason(user_id, registration) or 'registration_changed'}
            
            if fix_proposals:
                logger.info("Generated %d fix proposal(s)", len(fix_proposals))
                manager.schedule(manager.broadcast_dashboard({
                    "type": "fix",
                    "message": f"[{user_id}] {len(fix_proposals)} fix proposal(s) generated",
                    "user_id": user_id,
                }))
            else:
                logger.info("No specific fix proposals generated")
        else:
            logger.info("Skipping fix proposal generation due to low confidence")
        
        # 6. Determine recipient email
        to_email = config.email.admin_email or ""
        if registration and hasattr(registration, 'notification_email') and registration.notification_email:
            to_email = registration.notification_email
        
        # 7. Store proposals for review. Only the explicit apply endpoint publishes a branch.
        email_result = await email_service.send_analysis_email(
            to_email=to_email,
            analysis=analysis,
            proposals=fix_proposals,
            ast_trace=ast_trace,
            validation_result=validation_result,
            user_id=user_id,
            publication_target=_publication_target(registration) if registration and repo_info else '',
            report_id=report_id,
        )
        if user_registrations.get(user_id) is not registration:
            return {'status': 'skipped',
                    'reason': _registration_skip_reason(user_id, registration) or 'registration_changed'}
        if not isinstance(email_result, dict):
            email_result = {}
        report_id = email_result.get("report_id") or report_id or ""
        report_url = email_result.get("report_url", "")
        email_sent = email_result.get("email_sent", False)

        ws_payload = {
            "error_type": detected_error.error_type,
            "root_cause": analysis.root_cause,
            "confidence": confidence_score,
            "confidence_met": confidence_met,
            "ast_trace_available": ast_trace is not None,
            "validation_iterations": validation_result.total_iterations,
            "matching_iterations": validation_result.matching_iterations,
            "validation_evidence": validation_result.evidence,
            "fix_proposals_count": len(fix_proposals),
            "fix_summary": fix_proposals[0].explanation[:100] if fix_proposals else "No fix proposal generated",
            "email_sent": email_sent,
            "report_id": report_id,
            "report_url": report_url,
        }
        await manager.send_message(user_id, WebSocketMessage(
            type="analysis_complete",
            user_id=user_id,
            payload=ws_payload,
        ))

        logger.info("Analysis complete for user %s", user_id)
        return {'status': 'completed', 'report_id': report_id}
        
    except Exception as e:
        if user_registrations.get(user_id) is not registration:
            return {'status': 'skipped',
                    'reason': _registration_skip_reason(user_id, registration) or 'registration_changed'}
        logger.error("Error in analysis pipeline: %s", type(e).__name__)

        # Notify user of failure (best-effort; never let notification block return).
        try:
            await manager.send_message(user_id, WebSocketMessage(
                type="analysis_failed",
                user_id=user_id,
                payload={"error": "Analysis failed"},
            ))
        except Exception as notify_exc:
            logger.warning("Analysis failure notification failed: %s",
                           type(notify_exc).__name__)
        return {'status': 'failed', 'retryable': True, 'reason': 'analysis_error'}


async def _apply_remote_event(kind: str, payload) -> None:
    if kind == "dashboard":
        if isinstance(payload, dict):
            await manager._broadcast_dashboard_local(payload)
        return
    if not isinstance(payload, dict):
        logger.warning("Distributed event payload ignored: %s", type(payload).__name__)
        return
    if kind == "log":
        user_id = payload.get("user_id")
        entry = payload.get("entry")
        if not isinstance(user_id, str) or not isinstance(entry, dict):
            logger.warning("Distributed log event ignored: invalid payload")
            return
        try:
            log_entry = LogEntry.model_validate(entry)
        except Exception:
            logger.warning("Distributed log event ignored: invalid entry")
            return
        manager.add_log(user_id, log_entry, publish=False)
    elif kind == "service_message":
        user_id = payload.get("user_id")
        message = payload.get("message")
        if not isinstance(user_id, str) or not isinstance(message, dict):
            return
        try:
            parsed = WebSocketMessage.model_validate(message)
        except Exception:
            return
        await manager._send_message_local(user_id, parsed)
    elif kind == "close_dashboard_tokens":
        hashes = payload.get("token_hashes")
        if isinstance(hashes, list) and all(isinstance(h, str) for h in hashes):
            await manager.close_dashboard_for_token_hashes(hashes)
            await manager.close_service_for_token_hashes(hashes)
    elif kind == REGISTRATION_EVENT_KIND:
        action = payload.get('action')
        user_id = payload.get('user_id')
        if (action not in ('upsert', 'delete')
                or not isinstance(user_id, str)
                or not 1 <= len(user_id) <= 128
                or not re.fullmatch(r'[\w-][\w.-]*', user_id)):
            logger.warning("Distributed registration event ignored: invalid payload")
            return
        _changed, socket, clear_logs = await _sync_registration_from_store_detailed(user_id)
        if socket is not None:
            manager.disconnect(user_id, socket)
            await _close_service_socket(socket)
        if clear_logs:
            manager.clear_local_service_logs(user_id)
    elif kind == LIVE_CLOSE_EVENT_KIND:
        user_id = payload.get("user_id")
        connection_id = payload.get("connection_id")
        if (not isinstance(user_id, str) or not valid_service_id(user_id)
                or len(user_id) > 128
                or not isinstance(connection_id, str)
                or not 1 <= len(connection_id) <= 64):
            logger.warning("Distributed live close event ignored: invalid payload")
            return
        connection = manager.active_connections.get(user_id)
        websocket = manager.websockets.get(user_id)
        if (connection is not None and websocket is not None
                and connection.connection_id == connection_id):
            manager.disconnect(user_id, websocket)
            await _close_log_websocket(websocket, 1000)
    elif kind == CLEAR_LOGS_EVENT_KIND:
        user_id = payload.get("user_id")
        if (not isinstance(user_id, str) or not valid_service_id(user_id)
                or len(user_id) > 128):
            logger.warning("Distributed clear logs event ignored: invalid payload")
            return
        manager.clear_local_service_logs(user_id)
    else:
        logger.warning("Unknown distributed event ignored: %s", truncate_text(kind, 64))


async def _event_subscriber():
    backoff = 0.2
    while True:
        pubsub = None
        try:
            redis = _active_redis()
            if redis is None:
                raise RuntimeError("Redis unavailable")
            pubsub = redis.pubsub(ignore_subscribe_messages=True)
            await pubsub.subscribe(EVENTS_CHANNEL)
            backoff = 0.2
            while True:
                message = await pubsub.get_message(timeout=1.0)
                if not message:
                    continue
                if message.get("type") != "message":
                    continue
                raw = message.get("data")
                try:
                    text = raw if isinstance(raw, str) else raw.decode("utf-8")
                    obj = json.loads(text)
                except Exception:
                    logger.warning("Malformed distributed event ignored")
                    continue
                if (not isinstance(obj, dict) or not isinstance(obj.get("origin"), str)
                        or not isinstance(obj.get("kind"), str) or "payload" not in obj):
                    logger.warning("Malformed distributed envelope ignored")
                    continue
                if obj["origin"] == WORKER_ORIGIN:
                    continue
                try:
                    await _apply_remote_event(obj["kind"], obj["payload"])
                except Exception as exc:
                    logger.warning("Distributed event handling failed: %s", type(exc).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Distributed event subscriber error: %s", type(exc).__name__)
        finally:
            if pubsub is not None:
                try:
                    if hasattr(pubsub, "aclose"):
                        await pubsub.aclose()
                    else:
                        await pubsub.close()
                except Exception:
                    pass
        await asyncio.sleep(backoff)
        backoff = min(5.0, backoff * 2)


# ============================================================================
# Application Lifecycle
# ============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    global _registration_state_lock
    config = get_config()
    _registration_state_lock = asyncio.Lock()
    _checkout_local_locks.clear()
    _checkout_holder_tasks.clear()
    _checkout_attach_requests.clear()
    _checkout_attachment_tasks.clear()
    _checkout_attach_failures.clear()
    logger.info(r"""
    ╔═══════════════════════════════════════════════════════════════╗
    ║                                                               ║
    ║           ░█▀█░█░█░▀█▀░█▀█░░░░░█▀▀░█░█░█▀▄░█▀▀                ║    
    ║           ░█▀█░█░█░░█░░█░█░▄▄▄░█░░░█░█░█▀▄░█▀▀                ║
    ║           ░▀░▀░▀▀▀░░▀░░▀▀▀░░░░░▀▀▀░▀▀▀░▀░▀░▀▀▀                ║
    ║                                                               ║
    ║           AI-Driven AUTO-CURE Software System                 ║
    ║                                                               ║
    ╚═══════════════════════════════════════════════════════════════╝
        """)
    logger.info("═" * 60)
    logger.info("   SELF-HEALING SOFTWARE SYSTEM v2.0 - STARTING")
    logger.info("═" * 60)
    logger.info(f"  Server: {config.server.host}:{config.server.port}")
    logger.info(f"  WebSocket Path: {config.server.websocket_path}")
    logger.info(f"  AI Provider: {config.ai.provider}")
    logger.info(f"  Database: {config.database.type} ({config.database.host}:{config.database.port}/{config.database.database})")
    logger.info(f"  Python: {sys.executable}")
    try:
        ts_ver = importlib_metadata.version("tree-sitter")
    except importlib_metadata.PackageNotFoundError:
        ts_ver = "not installed"
    try:
        tsl_ver = importlib_metadata.version("tree-sitter-languages")
    except importlib_metadata.PackageNotFoundError:
        tsl_ver = "not installed"
    logger.info(f"  tree-sitter: {ts_ver}")
    logger.info(f"  tree-sitter-languages: {tsl_ver}")
    
    # Validate production configuration (security checks)
    from utils.validators import validate_production_config
    config_warnings = validate_production_config(config)
    if config_warnings:
        logger.warning("═" * 60)
        logger.warning("  CONFIGURATION WARNINGS:")
        for warning in config_warnings:
            logger.warning(f"  {warning}")
        logger.warning("═" * 60)
    
    # Ensure directories exist
    config.logs_path.mkdir(parents=True, exist_ok=True)
    config.temp_path.mkdir(parents=True, exist_ok=True)
    config.github.repos_base_path.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    
    # Initialize the selected report store
    _store = get_report_store()
    logger.info(f"  Report store: {config.database.type} ({_store.count()} reports)")

    # Initialize Redis cache (graceful — app works without it)
    redis_service = None
    try:
        from database.redis_service import redis_service
        await asyncio.wait_for(redis_service.initialize(),
                               timeout=5 if config.workers > 1 else 2)
        if redis_service._initialized:
            logger.info("  Redis cache: connected")
    except Exception as e:
        if config.workers > 1:
            raise RuntimeError("Multi-worker startup requires authenticated Redis") from None
        logger.warning(f"  Redis cache: unavailable ({type(e).__name__}) - running without cache")
    if config.workers > 1 and not (
            redis_service is not None and redis_service._initialized
            and redis_service.redis is not None):
        raise RuntimeError("Multi-worker startup requires authenticated Redis")
    event_task = None
    live_heartbeat_task = None
    if redis_service is not None and redis_service._initialized and redis_service.redis is not None:
        event_task = asyncio.create_task(_event_subscriber())

        async def _live_heartbeat_loop():
            while True:
                await asyncio.sleep(LIVE_CONNECTION_HEARTBEAT_SECONDS)
                redis = _active_redis()
                if redis is None:
                    continue
                try:
                    await manager.renew_live_claims(redis)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Live heartbeat failed: %s", type(exc).__name__)

        live_heartbeat_task = asyncio.create_task(_live_heartbeat_loop())

    # Load persisted registrations and re-attach repos (snapshot for concurrent events).
    _load_registrations()
    for uid, reg in list(user_registrations.items()):
        if user_registrations.get(uid) is not reg:
            continue
        try:
            result = await _initial_checkout_attach(reg)
            if result:
                logger.info(f"  Repo ready: {uid} -> {result.local_path}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("  Repo unavailable for %s: %s", uid, type(exc).__name__)
    registration_task = (asyncio.create_task(_registration_sync_loop())
                         if config.workers > 1 else None)

    # Periodic log-cache flush (every 10 minutes)
    async def _flush_loop():
        while True:
            await asyncio.sleep(600)  # 10 minutes
            manager.periodic_flush_all()
            logger.debug("Periodic log cache flush completed")

    flush_task = asyncio.create_task(_flush_loop())

    # Periodic git pull for all registered repos (keeps local repos up-to-date)
    pull_interval = config.github.pull_interval_minutes * 60  # Convert to seconds

    async def _periodic_pull_loop():
        while True:
            await asyncio.sleep(pull_interval)
            interval_seconds = pull_interval
            for uid in list(user_registrations.keys()):
                registration = user_registrations.get(uid)
                repo_info = user_repos.get(uid)
                if registration and repo_info and repo_info.local_path:
                    try:
                        target = _job_registration_target(registration)
                        payload = _normalize_job_payload(
                            CHECKOUT_PULL_JOB_KIND,
                            {
                                'user_id': uid,
                                'registration_target': target,
                                'reason': 'periodic',
                            },
                            truncate=True,
                        )
                        bucket = int(time.time() // max(1, interval_seconds))
                        key = (f'periodic_pull:{uid}:{target}:'
                               f'{int(interval_seconds)}:{bucket}')
                        get_job_store().enqueue(
                            CHECKOUT_PULL_JOB_KIND, payload, subject_id='',
                            scope_key=uid, idempotency_key=key,
                            max_attempts=CHECKOUT_ATTACH_MAX_ATTEMPTS)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("Periodic pull enqueue failed: %s",
                                       type(exc).__name__)
            logger.info("Periodic pull jobs enqueued for %d repo(s)", len(user_repos))

    pull_task = asyncio.create_task(_periodic_pull_loop()) if pull_interval > 0 else None
    if pull_task:
        logger.info(f"  Periodic pull: every {config.github.pull_interval_minutes} min")

    # Real-time server log broadcasting to dashboard (drains logger buffer every 1s)
    _ws_buf, _ws_lock = get_ws_log_buffer()

    async def _log_broadcast_loop():
        while True:
            await asyncio.sleep(1)
            entries = []
            with _ws_lock:
                while _ws_buf:
                    entries.append(_ws_buf.popleft())
            for entry in entries:
                try:
                    event = {"type": "server_log"}
                    for key, value in entry.items():
                        if isinstance(value, str):
                            event[key] = truncate_text(value, config.max_log_message_bytes)
                        elif isinstance(value, (int, float, bool)) or value is None:
                            event[key] = value
                    await manager.broadcast_dashboard(event)
                except Exception:
                    pass

    log_broadcast_task = asyncio.create_task(_log_broadcast_loop())
    job_task = asyncio.create_task(_job_worker_loop())
    
    try:
        yield
    finally:
        shutdown_redis = _active_redis()
        try:
            await manager.flush_all_service_log_writes()
        except Exception as exc:
            logger.warning("Service log shutdown flush failed: %s",
                           type(exc).__name__)
        if shutdown_redis is not None:
            try:
                await manager.drain_pending_claim_releases(shutdown_redis)
            except Exception as exc:
                logger.warning("Live claim shutdown drain failed: %s",
                               type(exc).__name__)
        if live_heartbeat_task is not None:
            live_heartbeat_task.cancel()
            await asyncio.gather(live_heartbeat_task, return_exceptions=True)
        if shutdown_redis is not None:
            try:
                await manager.release_live_claims(shutdown_redis)
            except Exception as exc:
                logger.warning("Live claim shutdown release failed: %s",
                               type(exc).__name__)
        tasks = {flush_task, log_broadcast_task, *manager.tasks,
                 *list(_checkout_attachment_tasks.values()),
                 *list(_checkout_holder_tasks)}
        if pull_task:
            tasks.add(pull_task)
        if event_task:
            tasks.add(event_task)
        if job_task:
            tasks.add(job_task)
        if registration_task:
            tasks.add(registration_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        manager.tasks.clear()
        manager.active_connections.clear()
        manager.websockets.clear()
        manager.live_claims.clear()
        manager.live_claim_releases.clear()
        manager.live_release_tasks.clear()
        manager._log_write_tails.clear()
        manager._log_generations.clear()
        manager._log_sequences.clear()
        manager._log_write_failed.clear()
        manager.dashboard_sockets.clear()
        manager.dashboard_users.clear()
        manager.dashboard_tokens.clear()
        manager.service_tokens.clear()
        manager.service_users.clear()
        manager.service_ids.clear()
        manager.service_kinds.clear()
        manager.log_buffers.clear()
        manager._has_errors.clear()
        _publishing_reports.clear()
        _publishing_claim_owners.clear()
        _checkout_local_locks.clear()
        _checkout_holder_tasks.clear()
        _checkout_attach_requests.clear()
        _checkout_attachment_tasks.clear()
        _checkout_attach_failures.clear()
        _registration_state_lock = None
        analyzer = get_log_analyzer()
        analyzer.recent_logs.clear()
        analyzer.detected_errors.clear()
        try:
            from database.redis_service import redis_service
            await redis_service.close()
        except Exception as exc:
            logger.warning('Redis shutdown failed: %s', type(exc).__name__)

    # Cleanup
    logger.info("═" * 60)
    logger.info("   SELF-HEALING SYSTEM SHUTDOWN COMPLETE")
    logger.info("═" * 60)


# ============================================================================
# FastAPI Application
# ============================================================================

app = FastAPI(
    title="Self-Healing Software System",
    description="WebSocket-based error detection and fix proposal system",
    version="2.0.0",
    lifespan=lifespan,
    docs_url=None if PROFILE == "production" else "/docs",
    redoc_url=None if PROFILE == "production" else "/redoc",
    openapi_url=None if PROFILE == "production" else "/openapi.json",
)


class SecurityMiddleware:
    """Pure ASGI production auth, ownership, CSRF and CORS-safe boundary."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _csrf_cookie(token: str) -> str:
        header = f"csrf_token={token}; Path=/; SameSite=lax; Max-Age={SESSION_TTL_SECONDS}"
        if COOKIE_SECURE:
            header += "; Secure"
        return header

    async def __call__(self, scope, receive, send):
        if PROFILE != "production" or scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        path = request.url.path
        method = request.method.upper()
        csrf_token = request.cookies.get("csrf_token") or generate_csrf_token()
        request.state.csrf_token = csrf_token
        cookie_header = self._csrf_cookie(csrf_token).encode("latin-1")

        async def send_with_cookie(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"set-cookie", cookie_header))
                message = {**message, "headers": headers}
            await send(message)

        async def respond(response):
            await response(scope, receive, send_with_cookie)

        if is_docs_path(path):
            await respond(JSONResponse({"detail": "Not Found"}, status_code=404))
            return
        if path == "/signup":
            await respond(JSONResponse({"detail": "Not Found"}, status_code=404))
            return
        if path in ("/v1/logs", "/v1/traces", "/metrics"):
            # OTLP and metrics routes authenticate service/metrics credentials or
            # an admin session inside the route itself.
            await self.app(scope, receive, send_with_cookie)
            return
        if (method not in SAFE_METHODS and path != "/api/v1/webhook/github"
                and path not in ("/login", "/signup", "/logout")):
            supplied = request.headers.get("X-CSRF-Token", "")
            if not csrf_matches(request.cookies.get("csrf_token", ""), supplied):
                await respond(JSONResponse({"detail": "CSRF token missing or invalid"}, status_code=403))
                return
        if (PROFILE == "production" and method not in SAFE_METHODS
                and path != "/api/v1/webhook/github" and is_api_path(path)):
            session_token = request.cookies.get("session_token")
            caller = _auth.get_session(session_token) if session_token else None
            rate_key = caller.username if caller is not None else _client_ip(request)
            allowed, _ = await _rate_check(rate_key, "api_mutation",
                                           config.rate_limits.api_mutations_per_minute, 60)
            if not allowed:
                await respond(_rate_limited_response())
                return
        if not is_public_path(path):
            session_token = request.cookies.get("session_token")
            user = _auth.get_session(session_token) if session_token else None
            if user is None:
                if is_api_path(path):
                    await respond(JSONResponse({"detail": "Authentication required"}, status_code=401))
                else:
                    await respond(RedirectResponse("/login", status_code=302))
                return
            request.state.user = user
            if is_admin_only(method, path) and user.role != "admin":
                await respond(JSONResponse({"detail": "Admin role required"}, status_code=403))
                return
            uid = service_id_from_path(path)
            if user.role != "admin" and uid and uid not in _visible_user_ids(user):
                await respond(JSONResponse({"detail": "User not found"}, status_code=404))
                return
            rid = report_id_from_path(path)
            if user.role != "admin" and rid:
                record = get_report_store().get(rid)
                if not record or record.user_id not in _visible_user_ids(user):
                    await respond(JSONResponse({"detail": "Report not found"}, status_code=404))
                    return
        await self.app(scope, receive, send_with_cookie)


app.add_middleware(
    BodyLimitMiddleware,
    max_request_bytes=config.max_request_bytes,
    max_upload_bytes=config.max_upload_bytes,
    upload_paths=("/upload/zip", "/upload/file"),
)
app.add_middleware(SecurityMiddleware)

# Add CORS middleware (outermost: last added wraps earlier middleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.server.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(ObservabilityMiddleware)
app.include_router(observability_router)
app.include_router(incidents_router)
app.include_router(ingestion_router)
app.include_router(github_app_router)

# Jinja2 templates and auth
_TEMPLATE_DIR = Path(__file__).parent / "templates"
_STATIC_DIR = Path(__file__).parent / "static"
_tpl = Jinja2Templates(directory=str(_TEMPLATE_DIR))


def _render_template(name: str, context: dict, status_code: int = 200):
    """Render Jinja templates across Starlette versions.

    Newer Starlette expects TemplateResponse(request, name, context=...),
    while older versions accept TemplateResponse(name, context, ...).
    """
    request = context.get("request")
    if isinstance(request, Request):
        context.setdefault("csrf_token", getattr(request.state, "csrf_token", ""))
        context.setdefault("show_signup", PROFILE != "production")
        context.setdefault("production_ui", PROFILE == "production")
    try:
        if isinstance(request, Request):
            return _tpl.TemplateResponse(request, name, context=context, status_code=status_code)
    except TypeError:
        pass
    return _tpl.TemplateResponse(name, context, status_code=status_code)  # type: ignore[call-arg]


def _get_user(request: Request):
    """Return the authenticated User or None (production uses middleware state)."""
    if PROFILE == "production":
        return getattr(request.state, "user", None)
    token = request.cookies.get("session_token")
    if token:
        return _auth.get_session(token)
    return None


def _is_admin_caller(caller) -> bool:
    if PROFILE == "production":
        return caller is not None and caller.role == "admin"
    return caller is None or caller.role == "admin"


def _visible_user_ids(user) -> set[str]:
    """Production viewer visibility: non-empty owner and uid/owner match."""
    if user is None:
        return set()
    if user.role == "admin":
        return set(user_registrations.keys())
    visible = set()
    for uid in user_registrations:
        owner = _registration_owners.get(uid, "")
        if owner and (uid == user.username or owner == user.username):
            visible.add(uid)
    return visible


def _check_body_service(request: Request, body) -> None:
    if PROFILE != "production" or not isinstance(body, dict):
        return
    if 'user_id' not in body:
        return
    user_id = body.get('user_id')
    if not isinstance(user_id, str):
        raise HTTPException(status_code=400, detail="Invalid user_id")
    caller = _get_user(request)
    if caller is None or caller.role != "admin":
        if user_id and user_id not in _visible_user_ids(caller):
            raise HTTPException(status_code=404, detail="User not found")


def _set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        "session_token", token, httponly=True, samesite="lax",
        max_age=SESSION_TTL_SECONDS, path="/", secure=COOKIE_SECURE,
    )


def _clear_session_cookie(response) -> None:
    response.delete_cookie(
        "session_token", path="/", secure=COOKIE_SECURE,
        httponly=True, samesite="lax",
    )


def _publish_revoked(hashes):
    if hashes:
        manager._publish("close_dashboard_tokens", {"token_hashes": list(hashes)})


def _client_ip(request) -> str:
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    return host or "unknown"


def _rate_limited_response() -> JSONResponse:
    return JSONResponse({"detail": "Rate limit exceeded"}, status_code=429,
                        headers={"Retry-After": "60"})


async def _rate_check(key: str, limit_type: str, max_requests: int, window: int = 60):
    from utils import cache
    return await cache.check_rate(key, limit_type, max_requests, window)


# ============================================================================
# Page Routes (HTML dashboard served by FastAPI)
# ============================================================================

@app.get("/login", include_in_schema=False)
async def page_login(request: Request):
    if _get_user(request):
        return RedirectResponse("/")
    return _render_template("login.html", {"request": request})


@app.post("/login", include_in_schema=False)
async def page_login_submit(request: Request, username: str = Form(...), password: str = Form(...),
                            csrf_token: str = Form("")):
    if PROFILE == "production" and not csrf_matches(request.cookies.get("csrf_token", ""), csrf_token):
        return _render_template("login.html", {"request": request, "error": "Invalid CSRF token"}, status_code=403)
    allowed, _ = await _rate_check(_client_ip(request), "login",
                                   config.rate_limits.login_attempts_per_minute, 60)
    if not allowed:
        return _rate_limited_response()
    user = _auth.verify_user(username, password)
    if not user:
        return _render_template("login.html", {"request": request, "error": "Invalid username or password"})
    revoked = _auth.revoked_session_hashes(user.username)
    _auth.delete_user_sessions(user.username)
    await manager.close_dashboard_for(user.username)
    await manager.close_service_for(user.username)
    await manager.close_dashboard_for_token_hashes(revoked)
    await manager.close_service_for_token_hashes(revoked)
    _publish_revoked(revoked)
    token = _auth.create_session(user)
    resp = RedirectResponse("/", status_code=302)
    _set_session_cookie(resp, token)
    return resp


@app.post("/logout", include_in_schema=False)
async def page_logout(request: Request):
    try:
        form = await request.form()
    except Exception:
        form = None
    tokens = form.getlist("csrf_token") if form is not None else []
    if PROFILE == "production":
        supplied = tokens[0] if len(tokens) == 1 else ""
        if (not isinstance(supplied, str)
                or not csrf_matches(request.cookies.get("csrf_token", ""), supplied)):
            return _render_template("login.html", {
                "request": request, "error": "Invalid CSRF token"}, status_code=403)
    token = request.cookies.get("session_token")
    if token:
        token_hash = _token_hash(token)
        _auth.delete_session(token)
        await manager.close_dashboard_for_token_hashes({token_hash})
        await manager.close_service_for_token_hashes({token_hash})
        _publish_revoked([token_hash])
    resp = RedirectResponse("/login", status_code=302)
    _clear_session_cookie(resp)
    return resp


@app.get("/signup", include_in_schema=False)
async def page_signup(request: Request):
    if PROFILE == "production":
        raise HTTPException(status_code=404, detail="Not Found")
    if _get_user(request):
        return RedirectResponse("/")
    return _render_template("signup.html", {"request": request})


@app.post("/signup", include_in_schema=False)
async def page_signup_submit(request: Request, username: str = Form(...), password: str = Form(...),
                             csrf_token: str = Form("")):
    if PROFILE == "production":
        raise HTTPException(status_code=404, detail="Not Found")
    username = username.strip()
    if not username or not password:
        return _render_template("signup.html", {"request": request, "error": "Username and password are required"})
    if len(username) < 3:
        return _render_template("signup.html", {"request": request, "error": "Username must be at least 3 characters"})
    if len(password) < 4:
        return _render_template("signup.html", {"request": request, "error": "Password must be at least 4 characters"})
    if _auth.user_exists(username):
        return _render_template("signup.html", {"request": request, "error": "Username already taken"})
    try:
        _auth.create_user(username, password, role="viewer")
    except Exception:
        return _render_template("signup.html", {"request": request, "error": "Could not create account"})
    user = _auth.verify_user(username, password)
    if not user:
        return _render_template("signup.html", {"request": request, "error": "Account created but login failed"})
    revoked = _auth.revoked_session_hashes(user.username)
    _auth.delete_user_sessions(user.username)
    await manager.close_dashboard_for(user.username)
    await manager.close_service_for(user.username)
    await manager.close_dashboard_for_token_hashes(revoked)
    await manager.close_service_for_token_hashes(revoked)
    _publish_revoked(revoked)
    token = _auth.create_session(user)
    resp = RedirectResponse("/", status_code=302)
    _set_session_cookie(resp, token)
    return resp


@app.get("/", include_in_schema=False)
async def page_dashboard(request: Request):
    user = _get_user(request)
    if not user:
        return RedirectResponse("/login")
    return _render_template("dashboard.html", {"request": request, "user": user, "page": "dashboard"})


@app.get("/connections", include_in_schema=False)
async def page_connections(request: Request):
    user = _get_user(request)
    if not user:
        return RedirectResponse("/login")
    return _render_template("connections.html", {"request": request, "user": user, "page": "connections"})


@app.get("/logs", include_in_schema=False)
async def page_logs(request: Request):
    user = _get_user(request)
    if not user:
        return RedirectResponse("/login")
    return _render_template("logs.html", {"request": request, "user": user, "page": "logs"})


@app.get("/incidents", include_in_schema=False)
async def page_incidents(request: Request):
    user = _get_user(request)
    if not user:
        return RedirectResponse("/login")
    return _render_template("incidents.html", {
        "request": request, "user": user, "page": "incidents",
        "production_ui": PROFILE == "production",
    })


@app.get("/reports", include_in_schema=False)
async def page_reports(request: Request):
    user = _get_user(request)
    if not user:
        return RedirectResponse("/login")
    return _render_template("reports.html", {"request": request, "user": user, "page": "reports"})


@app.get("/integration", include_in_schema=False)
async def page_integration(request: Request):
    user = _get_user(request)
    if not user:
        return RedirectResponse("/login")
    if user.role != "admin":
        return RedirectResponse("/")
    scheme = request.url.scheme
    ws_scheme = "wss" if scheme == "https" else "ws"
    server_url = f"{scheme}://{request.url.netloc}"
    ws_url = f"{ws_scheme}://{request.url.netloc}"
    return _render_template("integration.html", {
        "request": request, "user": user, "page": "integration",
        "server_url": server_url, "ws_url": ws_url,
    })


@app.get("/visualizer", include_in_schema=False)
async def page_visualizer(request: Request, repo: Optional[str] = Query(None)):
    """Serve the React-based AST Visualizer SPA.

    When ?repo=<user_id> is present, injects an auto-load script that
    fetches the pre-computed visualization data and feeds it to the SPA
    by intercepting the upload call and auto-triggering the file input.
    """
    user = _get_user(request)
    if not user:
        return RedirectResponse("/login")
    if repo:
        if not valid_service_id(repo):
            raise HTTPException(status_code=400, detail="Invalid repo identifier")
        if PROFILE == "production" and user.role != "admin" and repo not in _visible_user_ids(user):
            raise HTTPException(status_code=404, detail="User not found")

    # Locate the compiled React SPA's index.html
    static_index = _STATIC_DIR / "visualizer" / "index.html"
    react_index = Path(__file__).parent.parent / "Visualizer" / "AiHealingSystem" / "dist" / "index.html"
    index_path = None
    for idx in (static_index, react_index):
        if idx.exists():
            index_path = idx
            break

    if not index_path:
        # Fallback to template-based visualizer
        return _render_template("visualizer.html", {
            "request": request, "user": user, "page": "visualizer",
            "visualizer_url": "http://localhost:5173",
        })

    html = index_path.read_text(encoding="utf-8")
    injected = csrf_fetch_script() if PROFILE == "production" else ""

    if repo:
        repo_js = json.dumps(repo).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        _AUTOLOAD_SCRIPT = """<script>
(function(){
  var REPO_ID = %s;
  var _origFetch = window.fetch;
  window.fetch = function(url, opts) {
    if (typeof url === 'string' && url.indexOf('/upload/zip') !== -1 && opts && opts.method === 'POST') {
      return _origFetch('/api/v1/repo/' + encodeURIComponent(REPO_ID) + '/visualize')
        .then(function(r) { return r.json(); })
        .then(function(data) {
          return new Response(JSON.stringify(data), {status:200, headers:{'Content-Type':'application/json'}});
        });
    }
    return _origFetch.apply(this, arguments);
  };
  function tryAutoUpload() {
    var input = document.querySelector('input[type="file"][accept=".zip"]');
    if (!input) return false;
    var dt = new DataTransfer();
    dt.items.add(new File([''], 'repo.zip', {type:'application/zip'}));
    input.files = dt.files;
    input.dispatchEvent(new Event('change', {bubbles:true}));
    return true;
  }
  var _obs = new MutationObserver(function() {
    if (tryAutoUpload()) _obs.disconnect();
  });
  window.addEventListener('DOMContentLoaded', function() {
    if (!tryAutoUpload()) _obs.observe(document.body, {childList:true, subtree:true});
    setTimeout(function(){ _obs.disconnect(); }, 15000);
  });
})();
</script>""" % repo_js
        injected = injected + "\n" + _AUTOLOAD_SCRIPT if injected else _AUTOLOAD_SCRIPT

    if injected:
        marker = '<script type="module"'
        position = html.find(marker)
        if position == -1:
            position = html.find("</head>")
        if position == -1:
            html = injected + "\n" + html
        else:
            html = html[:position] + injected + "\n" + html[position:]

    return HTMLResponse(content=html)


# ============================================================================
# WebSocket Endpoint - Log Streaming
# ============================================================================

def _log_websocket_auth(websocket: WebSocket) -> tuple[Optional[str], Optional[str]]:
    headers = websocket.headers
    try:
        auth_values = headers.getlist("authorization")
    except Exception:
        raw = headers.get("authorization")
        auth_values = [] if raw is None else [raw]
    if auth_values:
        if len(auth_values) != 1:
            return None, None
        value = auth_values[0]
        if not isinstance(value, str):
            return None, None
        match = re.fullmatch(
            r'[ \t]*[Bb][Ee][Aa][Rr][Ee][Rr][ \t]+(\S+)[ \t]*', value)
        if not match:
            return None, None
        token = match.group(1)
        if not token or any(ch.isspace() for ch in token):
            return None, None
        return 'bearer', token
    cookie = websocket.cookies.get("session_token")
    if isinstance(cookie, str) and cookie:
        return 'cookie', cookie
    return None, None


def _log_websocket_token(websocket: WebSocket) -> Optional[str]:
    return _log_websocket_auth(websocket)[1]


async def _close_log_websocket(websocket: WebSocket, code: int = 1008) -> None:
    try:
        await websocket.close(code=code)
    except Exception:
        pass


async def _reject_log_websocket(websocket: WebSocket) -> None:
    observe_ws_connection("rejected", len(manager.active_connections))
    await _close_log_websocket(websocket, 1008)


def _production_session_auth(token: Optional[str], user_id: str):
    if not isinstance(token, str) or not token:
        return None
    user = _auth.get_session(token)
    if user is None or user_id not in _visible_user_ids(user):
        return None
    return user


def _production_service_token_auth(token: Optional[str], user_id: str):
    if not valid_service_token_format(token):
        return None
    record = _auth.verify_service_token(token)
    if record is None or record.service_id != user_id:
        return None
    if user_registrations.get(user_id) is None:
        return None
    account = _auth.get_user_by_username(record.username)
    if account is None or getattr(account, 'disabled', False):
        return None
    if user_id not in _visible_user_ids(account):
        return None
    return record, account


@app.websocket("/ws/logs/{user_id}")
async def websocket_logs(websocket: WebSocket, user_id: str):
    """
    WebSocket endpoint for receiving live logs from user services.
    
    User services connect here and stream their logs in real-time.
    When an error is detected, it triggers the analysis pipeline.
    """
    if PROFILE == "production":
        origin = websocket.headers.get("origin")
        host = websocket.headers.get("host", "")
        if not valid_websocket_origin(origin, host):
            await _reject_log_websocket(websocket)
            return
        source, credential = _log_websocket_auth(websocket)
        service_branch = (
            source == 'bearer' and isinstance(credential, str)
            and credential.startswith(SERVICE_TOKEN_PREFIX))
        auth = (_production_service_token_auth(credential, user_id)
                if service_branch
                else _production_session_auth(credential, user_id))
        if auth is None:
            await _reject_log_websocket(websocket)
            return
        try:
            await websocket.accept()
        except Exception:
            return
        if service_branch:
            auth = _production_service_token_auth(credential, user_id)
            if auth is None:
                await _reject_log_websocket(websocket)
                return
            _record, account = auth
            previous, connection_id = manager.register_connection(
                websocket, user_id, username=account.username,
                token=credential, auth_kind='service_token')
        else:
            session_user = _production_session_auth(credential, user_id)
            if session_user is None:
                await _reject_log_websocket(websocket)
                return
            previous, connection_id = manager.register_connection(
                websocket, user_id, username=session_user.username,
                token=credential, auth_kind='session')
        if previous is not None:
            try:
                await previous.close(code=1000)
            except (RuntimeError, WebSocketDisconnect, OSError):
                pass
        if manager.websockets.get(user_id) is not websocket:
            return
    else:
        previous, connection_id = await manager.connect(websocket, user_id)
    if manager.websockets.get(user_id) is not websocket:
        return
    if not await manager.claim_live_socket(websocket, user_id, connection_id):
        return
    if manager.websockets.get(user_id) is not websocket:
        return
    if PROFILE == "production":
        logger.info(f"✓ WebSocket connected: user={truncate_text(user_id, 128)}, conn={connection_id[:8]}")

    # Broadcast connection event to dashboard watchers
    manager.schedule(manager.broadcast_dashboard({
        "type": "connection",
        "message": f"Service connected: {user_id}",
        "user_id": user_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }))

    try:
        while True:
            try:
                frame = await websocket.receive()
                if frame['type'] == 'websocket.disconnect':
                    break
                if manager.websockets.get(user_id) is not websocket:
                    break
                frame_text = frame.get('text')
                frame_bytes = (frame_text.encode('utf-8', errors='replace')
                               if isinstance(frame_text, str) else (frame.get('bytes') or b''))
                if len(frame_bytes) > config.max_ws_message_bytes:
                    logger.warning("WebSocket log frame too large for %s",
                                   truncate_text(user_id, 128))
                    await websocket.close(code=1009)
                    break
                data = json.loads(frame_text or frame.get('bytes') or '')
                log_entry = LogEntry.model_validate(data)
                log_entry.user_id = user_id
                bounded_entry = manager.add_log(user_id, log_entry)
                try:
                    record_log_incident(user_id, bounded_entry)
                except Exception as exc:
                    logger.warning("Incident record failed: %s", type(exc).__name__)

                # Broadcast ALL logs to dashboard so the Logs page shows live data
                manager.schedule(manager.broadcast_dashboard({
                    "type": "log",
                    "user_id": truncate_text(user_id, 128),
                    "level": bounded_entry.level,
                    "message": truncate_text(bounded_entry.message, min(300, config.max_log_message_bytes)),
                    "timestamp": bounded_entry.timestamp.isoformat(),
                    "source_file": truncate_text(bounded_entry.source_file, 256),
                }))
                
                # Check if this is an error
                if bounded_entry.level.upper() in ["ERROR", "FATAL", "CRITICAL"]:
                    if _is_non_actionable_log(bounded_entry):
                        logger.info("Ignoring non-actionable error for user %s",
                                    truncate_text(user_id, 128))
                        continue
                    logger.warning("Error detected for user %s",
                                   truncate_text(user_id, 128))
                    
                    registration = user_registrations.get(user_id)
                    target = _job_registration_target(registration) if registration else ''
                    scope_key = user_id if registration else ''
                    try:
                        payload = _normalize_job_payload(
                            ANALYSIS_JOB_KIND,
                            {
                                'user_id': user_id,
                                'registration_target': target,
                                'log_entry': bounded_entry.model_dump(mode='json'),
                            },
                            truncate=True,
                        )
                    except Exception as exc:
                        logger.warning("Analysis job payload rejected for %s: %s",
                                       truncate_text(user_id, 128), type(exc).__name__)
                        await manager.send_message(user_id, WebSocketMessage(
                            type="analysis_failed",
                            user_id=user_id,
                            payload={"error": "Analysis failed"},
                        ))
                        continue
                    claim_owner = _new_job_owner()
                    try:
                        job = get_job_store().enqueue_claimed(
                            ANALYSIS_JOB_KIND, payload, subject_id='',
                            scope_key=scope_key, idempotency_key=None,
                            owner=claim_owner, lease_seconds=JOB_LEASE_SECONDS,
                            max_attempts=JOB_MAX_ATTEMPTS)
                    except Exception as exc:
                        logger.warning("Analysis job enqueue failed for %s: %s",
                                       truncate_text(user_id, 128), type(exc).__name__)
                        await manager.send_message(user_id, WebSocketMessage(
                            type="analysis_failed",
                            user_id=user_id,
                            payload={"error": "Analysis failed"},
                        ))
                        continue
                    await manager.send_message(user_id, WebSocketMessage(
                        type="error_received",
                        user_id=user_id,
                        payload={"message": "Error logged and queued for analysis"},
                    ))
                    if job.status == 'running' and job.lease_owner == claim_owner:
                        attempted = [False]
                        manager.schedule(_run_claimed_job(
                            job.job_id, claim_owner, attempted))
                    
            except (ValidationError, json.JSONDecodeError, UnicodeDecodeError) as e:
                logger.warning("Invalid log format from %s: %s",
                               truncate_text(user_id, 128), type(e).__name__)
                await manager.send_message(user_id, WebSocketMessage(
                    type="error",
                    user_id=user_id,
                    payload={"message": "Invalid log format",
                             "details": type(e).__name__},
                ))
                
    except WebSocketDisconnect:
        pass
    finally:
        if manager.disconnect(user_id, websocket):
            await manager.broadcast_dashboard({
                'type': 'disconnection', 'message': f'Service disconnected: {user_id}',
                'user_id': user_id, 'timestamp': datetime.now(timezone.utc).isoformat(),
            })


@app.websocket("/ws/dashboard")
async def websocket_dashboard(websocket: WebSocket):
    """
    WebSocket endpoint for the dashboard UI.
    Receives broadcast events about errors, analyses, fixes, and PRs.
    """
    session_token = websocket.cookies.get("session_token")
    session_user = _auth.get_session(session_token) if session_token else None
    if PROFILE == "production":
        origin = websocket.headers.get("origin")
        host = websocket.headers.get("host", "")
        if (session_user is None or session_user.role != "admin"
                or not valid_websocket_origin(origin, host)):
            await websocket.close(code=1008)
            return
    await manager.add_dashboard(
        websocket,
        username=session_user.username if session_user else None,
        token=session_token if session_user else None,
    )
    logger.info("Dashboard watcher connected")
    try:
        while True:
            message = await websocket.receive()
            if message['type'] == 'websocket.disconnect':
                break
            text = message.get('text')
            raw = (text.encode('utf-8', errors='replace') if isinstance(text, str)
                   else (message.get('bytes') or b''))
            if len(raw) > config.max_ws_message_bytes:
                await websocket.close(code=1009)
                break
    except WebSocketDisconnect:
        pass
    finally:
        manager.remove_dashboard(websocket)


# ============================================================================
# REST API Endpoints - User Registration & Configuration
# ============================================================================

@app.post("/api/v1/register")
async def register_user(registration: UserRegistration, request: Request, background_tasks: BackgroundTasks):
    """
    Register a new user with their repository access.
    
    Save the service ID, repository URL, base branch and optional contact and token.
    Registration attempts to create a viewer account and queues a separate clone.
    Check the repository status for readiness before streaming logs to the returned URL.
    """
    user_id = registration.user_id
    if len(user_id) > 128 or not re.fullmatch(r'[\w-][\w.-]*', user_id):
        raise HTTPException(status_code=400, detail='Invalid service identifier')
    if (len(registration.repo_url) > 2048 or len(registration.base_branch) > 255
            or len(registration.email or "") > 254 or len(registration.notification_email or "") > 254
            or len(registration.repo_token or "") > 4096
            or len(getattr(registration, "access_token", "") or "") > 4096):
        raise HTTPException(status_code=400, detail='Registration field exceeds limits')
    
    if not registration.repo_url.strip():
        raise HTTPException(status_code=400, detail="repo_url is required. Provide a Git repository URL.")
    if not registration.base_branch.strip():
        raise HTTPException(status_code=400, detail="base_branch is required. Provide the branch to analyze.")

    # Track which authenticated user created this registration
    caller = _get_user(request)
    owner = caller.username if caller else ""
    old_socket = None
    revoked_hashes = []
    async with _registration_lock():
        try:
            existing = get_token_store().get_registration(user_id)
        except Exception as exc:
            logger.warning("Failed to read registration store: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail='Registration could not be saved') from None
        if existing is not None:
            raise HTTPException(status_code=409, detail="User already registered")
        try:
            created = _create_registration(registration, owner=owner)
        except Exception as exc:
            logger.warning("Failed to persist registration: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail='Registration could not be saved') from None
        if not created:
            raise HTTPException(status_code=409, detail="User already registered")
        try:
            revoked_hashes = _auth.revoke_service_token(user_id)
        except Exception as exc:
            logger.warning("Failed to revoke stale service token: %s", type(exc).__name__)
            try:
                get_token_store().delete_registration(user_id)
            except Exception as comp_exc:
                logger.warning("Failed to compensate registration creation: %s",
                               type(comp_exc).__name__)
            raise HTTPException(status_code=503, detail='Registration could not be saved') from None
        old_socket = _clear_local_registration_extras_locked(user_id)
        user_repos.pop(user_id, None)
        _checkout_attach_failures.pop(user_id, None)
        _registration_owners[user_id] = owner
        user_registrations[user_id] = registration
    if revoked_hashes:
        await manager.close_service_for_token_hashes(revoked_hashes)
        _publish_revoked(revoked_hashes)
    if old_socket is not None:
        manager.disconnect(user_id, old_socket)
        await _close_service_socket(old_socket)
    await manager.clear_service_logs(user_id, publish=True, best_effort=True)
    _publish_registration_event('upsert', user_id)
    
    # Trusted-local creates a viewer account so the user appears in the logs filter.
    if PROFILE == "trusted-local":
        try:
            _auth.create_user(user_id, user_id, role="viewer")
            logger.info(f"Auth account created for {user_id}")
        except Exception:
            # May already exist
            pass
    
    target = _job_registration_target(registration)
    try:
        payload = _normalize_job_payload(
            CHECKOUT_ATTACH_JOB_KIND,
            {
                'user_id': user_id,
                'registration_target': target,
                'reason': 'register',
                'broadcast': True,
            },
            truncate=True,
        )
        claim_owner = _new_job_owner()
        job = get_job_store().enqueue_claimed(
            CHECKOUT_ATTACH_JOB_KIND, payload, subject_id='',
            scope_key=user_id,
            idempotency_key=f'checkout_attach:{user_id}:{target}:{uuid4().hex}',
            owner=claim_owner, lease_seconds=JOB_LEASE_SECONDS,
            max_attempts=CHECKOUT_ATTACH_MAX_ATTEMPTS)
    except Exception as exc:
        logger.warning("Clone job enqueue failed for %s: %s",
                       truncate_text(user_id, 128), type(exc).__name__)
        raise HTTPException(status_code=503,
                            detail='Clone job queue unavailable') from None
    _schedule_claimed_job(background_tasks, job, claim_owner)
    
    ws_url = str(request.url_for('websocket_logs', user_id=user_id))
    
    logger.info(f"User registered: {user_id}")
    
    return {
        "status": "success",
        "user_id": user_id,
        "message": "Registration successful. Repository clone started. Add the WebSocket client snippet to your service.",
        "websocket_url": ws_url,
        "repo_url": registration.repo_url,
        "base_branch": registration.base_branch,
    }


@app.get("/api/v1/user/{user_id}")
async def get_user(user_id: str):
    """Get user registration details."""
    if user_id not in user_registrations:
        raise HTTPException(status_code=404, detail="User not found")
    
    reg = user_registrations[user_id]
    return {
        "user_id": user_id,
        "repo_url": reg.repo_url,
        "base_branch": reg.base_branch,
        "registered_at": reg.created_at.isoformat(),
        "connected": await manager.is_connected(user_id),
    }


@app.delete("/api/v1/user/{user_id}")
async def unregister_user(user_id: str):
    """Unregister a user and clean up their data."""
    socket = None
    revoked_hashes = []
    delete_error = False
    status_error = None
    async with _registration_lock():
        try:
            existing = get_token_store().get_registration(user_id)
        except Exception as exc:
            logger.warning("Failed to read registration: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail='Registration could not be deleted') from None
        if existing is not None:
            try:
                revoked_hashes = _auth.revoke_service_token(user_id)
            except Exception as exc:
                logger.warning("Failed to revoke service token: %s", type(exc).__name__)
                raise HTTPException(status_code=503, detail='Service token could not be revoked') from None
        try:
            deleted = get_token_store().delete_registration(user_id)
        except Exception as exc:
            logger.warning("Failed to delete registration: %s", type(exc).__name__)
            delete_error = True
        else:
            if deleted:
                _changed, socket = _remove_local_registration_locked(user_id)
                if existing is None:
                    try:
                        revoked_hashes = _auth.revoke_service_token(user_id)
                    except Exception as exc:
                        logger.warning("Failed to revoke raced service token: %s",
                                       type(exc).__name__)
            elif user_id in user_registrations:
                status_error = 409
            else:
                status_error = 404
    if delete_error:
        if revoked_hashes:
            await manager.close_service_for_token_hashes(revoked_hashes)
            _publish_revoked(revoked_hashes)
        raise HTTPException(status_code=503, detail='Registration could not be deleted')
    if status_error is not None:
        if revoked_hashes:
            await manager.close_service_for_token_hashes(revoked_hashes)
            _publish_revoked(revoked_hashes)
        if status_error == 409:
            raise HTTPException(status_code=409, detail='Registration is missing from storage')
        raise HTTPException(status_code=404, detail="User not found")
    if socket is not None:
        manager.disconnect(user_id, socket)
        await _close_service_socket(socket)
    if revoked_hashes:
        await manager.close_service_for_token_hashes(revoked_hashes)
        _publish_revoked(revoked_hashes)
    await manager.clear_service_logs(user_id, publish=True, best_effort=True)
    _publish_registration_event('delete', user_id)
        
    logger.info(f"✓ User unregistered: {user_id}")
    
    return {"status": "success", "message": "User unregistered successfully"}


def _service_token_binding_account(user_id: str, caller):
    candidate = ""
    if (caller is not None
            and isinstance(getattr(caller, "username", None), str)
            and caller.username):
        candidate = caller.username
    if not candidate:
        owner = _registration_owners.get(user_id, "")
        if isinstance(owner, str) and owner:
            candidate = owner
    if not candidate:
        candidate = "admin"

    def _active(username):
        if not username:
            return None
        user = _auth.get_user_by_username(username)
        if user is not None and not getattr(user, "disabled", False):
            return user
        return None

    account = _active(candidate)
    if account is not None:
        return account
    if candidate != "admin":
        return _active("admin")
    return None


@app.post("/api/v1/repo/{user_id}/service-token")
async def create_service_token(user_id: str, request: Request):
    """Create or rotate the single production service ingestion token."""
    if not valid_service_id(user_id) or len(user_id) > 128:
        raise HTTPException(status_code=404, detail="Service not found")
    caller = _get_user(request)
    pending_hashes = []
    response_data = None
    error = None
    async with _registration_lock():
        if user_id not in user_registrations:
            error = (404, "Service not found")
        else:
            try:
                account = _service_token_binding_account(user_id, caller)
            except ValueError:
                account = None
                error = (400, "Invalid service or account")
            except Exception as exc:
                logger.warning("Service token account lookup failed: %s",
                               type(exc).__name__)
                account = None
                error = (503, "Service token store unavailable")
            if error is None and account is None:
                error = (503, "Account unavailable")
            if error is None:
                try:
                    raw_token, old_hashes = _auth.rotate_service_token(
                        user_id, account.username)
                except ValueError:
                    error = (400, "Invalid service or account")
                except Exception as exc:
                    logger.warning("Service token rotation failed: %s",
                                   type(exc).__name__)
                    error = (503, "Service token store unavailable")
                else:
                    pending_hashes.extend(old_hashes)
                    try:
                        existing = get_token_store().get_registration(user_id)
                    except Exception as exc:
                        logger.warning("Service token registration check failed: %s",
                                       type(exc).__name__)
                        try:
                            pending_hashes.extend(_auth.revoke_service_token(user_id))
                        except Exception as comp_exc:
                            logger.warning("Service token compensation failed: %s",
                                           type(comp_exc).__name__)
                        error = (503, "Service token store unavailable")
                    else:
                        if existing is None:
                            compensation_ok = True
                            try:
                                pending_hashes.extend(
                                    _auth.revoke_service_token(user_id))
                            except Exception as comp_exc:
                                logger.warning("Service token compensation failed: %s",
                                               type(comp_exc).__name__)
                                compensation_ok = False
                            error = ((404, "Service not found") if compensation_ok
                                     else (503, "Service token store unavailable"))
                        else:
                            response_data = {
                                "service_id": user_id,
                                "token": raw_token,
                                "binding_account": account.username,
                            }
    if pending_hashes:
        await manager.close_service_for_token_hashes(pending_hashes)
        _publish_revoked(pending_hashes)
    if error is not None:
        raise HTTPException(status_code=error[0], detail=error[1])
    return JSONResponse(response_data, headers={"Cache-Control": "no-store"})


@app.delete("/api/v1/repo/{user_id}/service-token")
async def revoke_service_token_endpoint(user_id: str):
    """Revoke the service ingestion token for a registered service."""
    if not valid_service_id(user_id) or len(user_id) > 128:
        raise HTTPException(status_code=404, detail="Service not found")
    hashes = []
    async with _registration_lock():
        if user_id not in user_registrations:
            raise HTTPException(status_code=404, detail="Service not found")
        try:
            hashes = _auth.revoke_service_token(user_id)
        except ValueError:
            raise HTTPException(status_code=400,
                                detail="Invalid service or account") from None
        except Exception as exc:
            logger.warning("Service token revocation failed: %s",
                           type(exc).__name__)
            raise HTTPException(status_code=503,
                                detail="Service token store unavailable") from None
    if hashes:
        await manager.close_service_for_token_hashes(hashes)
        _publish_revoked(hashes)
    return {"service_id": user_id, "revoked": bool(hashes)}


# ============================================================================
# REST API Endpoints - Repository Management
# ============================================================================

@app.post("/api/v1/repo/{user_id}/sync")
async def sync_repository(user_id: str, background_tasks: BackgroundTasks):
    """
    Trigger a git clone/pull to sync the user's repository.
    """
    if user_id not in user_registrations:
        raise HTTPException(status_code=404, detail="User not found")

    registration = user_registrations[user_id]
    if _current_checkout_failure(user_id, registration) is not None:
        _checkout_attach_failures.pop(user_id, None)
    _checkout_attach_requests.pop(user_id, None)

    target = _job_registration_target(registration)
    repo_info = user_repos.get(user_id)
    if repo_info and repo_info.local_path:
        kind = CHECKOUT_PULL_JOB_KIND
        raw_payload = {
            'user_id': user_id,
            'registration_target': target,
            'reason': 'sync',
        }
        idempotency_key = None
    else:
        kind = CHECKOUT_ATTACH_JOB_KIND
        raw_payload = {
            'user_id': user_id,
            'registration_target': target,
            'reason': 'sync',
            'broadcast': False,
        }
        idempotency_key = f'checkout_attach:{user_id}:{target}:{uuid4().hex}'
    try:
        payload = _normalize_job_payload(kind, raw_payload, truncate=True)
    except Exception as exc:
        raise HTTPException(status_code=400,
                            detail=_job_payload_error_detail(exc)) from None
    claim_owner = _new_job_owner()
    try:
        job = get_job_store().enqueue_claimed(
            kind, payload, subject_id='', scope_key=user_id,
            idempotency_key=idempotency_key, owner=claim_owner,
            lease_seconds=JOB_LEASE_SECONDS,
            max_attempts=_job_max_attempts(kind))
    except Exception as exc:
        logger.warning("Repository sync enqueue failed for %s: %s",
                       truncate_text(user_id, 128), type(exc).__name__)
        raise HTTPException(status_code=503, detail="Job queue unavailable") from None
    _schedule_claimed_job(background_tasks, job, claim_owner)
    return {"status": "queued", "message": "Repository sync started in background"}


@app.get("/api/v1/repo/{user_id}/status")
async def get_repo_status(user_id: str):
    """Get the status of the user's repository."""
    if user_id not in user_registrations:
        raise HTTPException(status_code=404, detail="User not found")
    
    repo_info = user_repos.get(user_id)
    
    if not repo_info:
        return {"status": "not_cloned", "message": "Checkout not ready. Check the repository URL, branch and server logs."}
    
    return {
        "status": "ready",
        "local_path": str(repo_info.local_path),
        "last_pulled": repo_info.last_pulled.isoformat() if repo_info.last_pulled else None,
        "current_branch": repo_info.current_branch,
        "latest_commit": repo_info.latest_commit,
    }


@app.get("/api/v1/repo/{user_id}/files")
async def list_repo_files(user_id: str, ext: Optional[str] = Query(None)):
    """List source files in a user's repo, optionally filtered by extension."""
    if user_id not in user_registrations:
        raise HTTPException(status_code=404, detail="User not found")
    repo_info = user_repos.get(user_id)
    if not repo_info:
        raise HTTPException(status_code=404, detail="Repository not cloned yet")
    local = Path(repo_info.local_path)
    if not local.exists():
        raise HTTPException(status_code=404, detail="Repository path not found on disk")
    sub = local
    from services.ast_service import EXTENSION_TO_LANGUAGE
    exts = {f".{e}" for e in (ext.split(",") if ext else [])}
    result = []
    for f in sorted(sub.rglob("*")):
        if not f.is_file() or f.resolve() != f.absolute():
            continue
        if any(part.startswith('.') or part in ('node_modules', '__pycache__', 'dist', 'build', '.git')
               for part in f.relative_to(sub).parts):
            continue
        rel = str(f.relative_to(sub)).replace("\\", "/")
        if ext and f.suffix not in exts:
            continue
        lang = EXTENSION_TO_LANGUAGE.get(f.suffix)
        if lang:
            result.append({"path": rel, "language": lang, "size": f.stat().st_size})
    return {"user_id": user_id, "repo_root": str(sub), "files": result[:500]}


@app.get("/api/v1/repo/{user_id}/visualize")
async def visualize_repo(user_id: str):
    """Process a user's repo and return full AST visualization data (cached)."""
    if user_id not in user_registrations:
        raise HTTPException(status_code=404, detail="User not found")
    repo_info = user_repos.get(user_id)
    if not repo_info:
        raise HTTPException(status_code=404, detail="Repository not cloned yet")
    local = Path(repo_info.local_path)
    if not local.exists():
        raise HTTPException(status_code=404, detail="Repository path not found on disk")
    sub = local
    # Check Redis cache
    cache_key = f"ast:repo:{user_id}:{repo_info.latest_commit or 'head'}"
    from utils.cache import get_cached, set_cached
    cached = await get_cached(cache_key)
    if cached is not None:
        return cached
    from services.ast_visualizer import get_ast_visualizer
    result = get_ast_visualizer().parse_repo_directory(str(sub), sub.name)
    if "error" in result and result["error"]:
        raise HTTPException(status_code=400, detail=result["error"])
    await set_cached(cache_key, result, ttl=3600)
    return result


@app.post("/api/v1/repo/{user_id}/ast")
async def get_repo_file_ast(user_id: str, request: Request):
    """Parse a file from a user's repo and return AST for the interactive visualizer."""
    if user_id not in user_registrations:
        raise HTTPException(status_code=404, detail=f"User '{user_id}' not found. Register the service first.")
    repo_info = user_repos.get(user_id)
    if not repo_info:
        raise HTTPException(status_code=404, detail=f"Repository for '{user_id}' not cloned yet")
    local = Path(repo_info.local_path)
    if not local.exists():
        raise HTTPException(status_code=404, detail="Repository path not found on disk")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON with {\"file_path\": \"...\"}")
    file_path = body.get("file_path", "") if isinstance(body, dict) else ""
    if not isinstance(file_path, str) or not file_path:
        raise HTTPException(status_code=400, detail="file_path is required in request body")
    if not _is_repo_relative_file(file_path, str(local)):
        raise HTTPException(status_code=404, detail=f"File not found: {file_path}")
    target = local / file_path
    from services.ast_visualizer import get_ast_visualizer
    viz = get_ast_visualizer()
    try:
        content = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise HTTPException(status_code=503, detail='Source file unavailable') from exc
    result = viz.parse_single_file(str(target), content)
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    result["source"] = content
    result["file_path"] = file_path
    return result


@app.get("/api/v1/repos/registered")
async def list_registered_repos(request: Request):
    """List registered repos. Admins see all; viewers see only their own."""
    caller = _get_user(request)
    repos = []
    logger.debug(f"list_registered_repos: {len(user_registrations)} registrations, caller={caller.username if caller else 'anon'}")
    for uid, reg in user_registrations.items():
        if PROFILE == "production":
            if not _is_admin_caller(caller) and uid not in _visible_user_ids(caller):
                continue
        elif caller and caller.role != "admin":
            # Trusted-local viewers keep existing permissive owner/username filter
            owner = _registration_owners.get(uid, '')
            if owner and owner != caller.username and uid != caller.username:
                continue
        repo_info = user_repos.get(uid)
        repos.append({
            "user_id": uid,
            "repo_url": reg.repo_url,
            "email": reg.email,
            "status": "ready" if repo_info else "not_cloned",
            "local_path": str(repo_info.local_path) if repo_info else None,
            "current_branch": repo_info.current_branch if repo_info else None,
            "latest_commit": repo_info.latest_commit if repo_info else None,
        })
    return {"repos": repos}


# ============================================================================
# REST API Endpoints - Error Analysis
# ============================================================================

# ── Server log file endpoint (reads logs/app.log) — MUST be before {user_id} routes ──

import re as _re

_ANSI_ESCAPE = _re.compile(r"\x1b\[[0-9;]*m")

_SERVER_LOG_RE = _re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"  # timestamp
    r" \| (\S+)"                                  # logger name
    r" \| (\w+)"                                  # level
    r" \| (.*)$"                                   # message
)
_APP_LOG_PATH = config.logs_path / 'app.log'

@app.get("/api/v1/logs/server")
async def get_server_logs(limit: int = Query(200, ge=1, le=1000), level: Optional[str] = None):
    """Read the last N lines from logs/app.log and return parsed entries."""
    if not _APP_LOG_PATH.exists():
        return {"logs": [], "total": 0}
    try:
        with _APP_LOG_PATH.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            stream.seek(max(0, size - config.max_request_bytes))
            raw = stream.read().decode("utf-8", errors="replace")
        lines = raw.strip().splitlines()
    except Exception:
        return {"logs": [], "total": 0}

    entries = []
    for line in lines:
        clean = _ANSI_ESCAPE.sub("", line)
        m = _SERVER_LOG_RE.match(clean)
        if m:
            ts, name, lvl, msg = m.groups()
            if level and lvl.upper() != level.upper():
                continue
            entries.append({
                "timestamp": ts,
                "logger": name,
                "level": lvl,
                "message": msg.strip(),
                "user_id": "server",
            })
        elif entries:
            # Continuation line (traceback, etc.) — append to last entry
            entries[-1]["message"] += "\n" + line

    # Return last N entries
    total = len(entries)
    entries = entries[-limit:]
    return {"logs": entries, "total": total}


@app.get("/api/v1/logs")
async def get_all_logs(request: Request, limit: int = 200):
    """Get recent logs from all visible users."""
    caller = _get_user(request)
    visible = _visible_user_ids(caller) if PROFILE == "production" else None
    all_logs = []
    candidate_uids = set(manager.log_buffers) | set(user_registrations)
    for uid in sorted(candidate_uids):
        if visible is not None and caller is not None and caller.role != "admin" and uid not in visible:
            continue
        if visible is not None and caller is None:
            continue
        logs = await manager.get_service_logs(uid)
        for log in logs[-limit:]:
            d = log.model_dump(mode="json")
            d["user_id"] = uid
            all_logs.append(d)
    all_logs.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    return {"logs": all_logs[:limit]}


@app.get("/api/v1/logs/{user_id}")
async def get_logs(user_id: str, limit: int = 100):
    """Get recent logs for a user."""
    logs = await manager.get_service_logs(user_id)
    return {
        "user_id": user_id,
        "total_logs": len(logs),
        "has_errors": any(
            log.level.upper() in ("ERROR", "FATAL", "CRITICAL")
            for log in logs),
        "logs": [log.model_dump() for log in logs[-limit:]],
    }


@app.delete("/api/v1/logs/{user_id}")
async def clear_user_logs(user_id: str):
    """Manually clear cached logs for a user (including error logs)."""
    try:
        cleared = await manager.clear_service_logs(
            user_id, publish=True, best_effort=False)
    except Exception as exc:
        logger.warning("Service log clear failed: %s", type(exc).__name__)
        cleared = False
    if not cleared:
        raise HTTPException(status_code=503, detail="Log store unavailable")
    return {"status": "cleared", "user_id": user_id}


class _RegisteredJobRoute(APIRoute):
    """Capture the registration before FastAPI reads and validates a typed request body."""

    def get_route_handler(self):
        dispatch = super().get_route_handler()

        async def handle(request: Request):
            registration = user_registrations.get(request.path_params['user_id'])
            if registration is None:
                raise HTTPException(status_code=404, detail='User not found')
            request.state.registration = registration
            return await dispatch(request)

        return handle


def _job_registration(request: Request) -> UserRegistration:
    """Check after the last request-time await, before queuing work."""
    registration = request.state.registration
    if user_registrations.get(registration.user_id) is not registration:
        raise HTTPException(status_code=409, detail='Registration changed. Check the repository and base branch before retrying.')
    return registration


_jobs = APIRouter(route_class=_RegisteredJobRoute)


@_jobs.post("/api/v1/analyze/{user_id}")
async def trigger_analysis(user_id: str, request: Request, background_tasks: BackgroundTasks):
    """Manually trigger error analysis for a user."""
    # Rate limit: configured analysis requests per minute per user (fail-closed)
    allowed, count = await _rate_check(user_id, "analysis",
                                       config.rate_limits.analysis_requests_per_minute, 60)
    registration = _job_registration(request)
    if not allowed:
        return _rate_limited_response()
    
    logs = await manager.get_service_logs(user_id)
    registration = _job_registration(request)
    errors = [log for log in logs if log.level.upper() in ('ERROR', 'FATAL', 'CRITICAL')
              and not _is_non_actionable_log(log)]
    
    if not errors:
        return {"status": "no_errors", "message": "No errors found in recent logs"}
    
    target = _job_registration_target(registration)
    queued = []
    claimed = []
    for error_log in errors[-5:]:  # Analyse last 5 errors
        try:
            payload = _normalize_job_payload(
                ANALYSIS_JOB_KIND,
                {
                    'user_id': user_id,
                    'registration_target': target,
                    'log_entry': error_log.model_dump(mode='json'),
                },
                truncate=True,
            )
        except Exception as exc:
            _cancel_claimed_jobs(claimed)
            raise HTTPException(status_code=400,
                                detail=_job_payload_error_detail(exc)) from None
        claim_owner = _new_job_owner()
        try:
            job = get_job_store().enqueue_claimed(
                ANALYSIS_JOB_KIND, payload, subject_id='', scope_key=user_id,
                idempotency_key=None, owner=claim_owner,
                lease_seconds=JOB_LEASE_SECONDS, max_attempts=JOB_MAX_ATTEMPTS)
        except Exception as exc:
            _cancel_claimed_jobs(claimed)
            logger.warning("Analysis job enqueue failed for %s: %s",
                           truncate_text(user_id, 128), type(exc).__name__)
            raise HTTPException(status_code=503,
                                detail="Job queue unavailable") from None
        claimed.append((job.job_id, claim_owner))
        queued.append((job, claim_owner))
    for job, claim_owner in queued:
        _schedule_claimed_job(background_tasks, job, claim_owner)

    return {
        "status": "queued",
        "message": f"Analysis started for {min(len(errors), 5)} error(s)",
        "error_count": len(errors),
        "job_ids": [job.job_id for job, _ in queued],
    }


# ============================================================================
# REST API Endpoints - Apply Fix Proposals
# ============================================================================

_PUBLISH_LOCK_TTL = 300
_PUBLISH_RENEW_SECONDS = 100


def _publish_lock_key(report_id: str) -> str:
    return f"{PUBLISH_LOCK_PREFIX}{report_id}"


def _active_publication_job(report_id: str):
    try:
        return get_job_store().active_publication(
            report_id, max_age_seconds=JOB_ORPHAN_SECONDS)
    except Exception as exc:
        logger.warning("Publication queue lookup failed: %s", type(exc).__name__)
        raise JobStoreUnavailable() from None


def _active_publication_job_or_raise(report_id: str):
    try:
        return _active_publication_job(report_id)
    except JobStoreUnavailable:
        raise HTTPException(status_code=503,
                            detail="Publication queue unavailable") from None


def _try_active_publication_job(report_id: str):
    try:
        return _active_publication_job(report_id)
    except JobStoreUnavailable:
        return None


async def _report_publishing(report_id: str) -> bool:
    if report_id in _publishing_reports:
        return True
    if _try_active_publication_job(report_id) is not None:
        return True
    redis = _active_redis()
    if redis is None:
        return False
    try:
        return await lock_exists(redis, _publish_lock_key(report_id))
    except Exception as exc:
        logger.warning("Publication lock lookup failed: %s", type(exc).__name__)
        return False


async def _acquire_publication_lock(report_id: str, *, conflict_detail: str,
                                    owner: Optional[str] = None):
    """Acquire the distributed publication lock; returns the held Redis client or None.

    None means no distributed lock is held (Redis unavailable or single-worker
    Redis error fallback to the local claim only). Raises HTTP 409 when another
    worker holds the lock, and HTTP 503 for multi-worker Redis errors.
    """
    redis = _active_redis()
    if redis is None:
        return None
    key = _publish_lock_key(report_id)
    lock_owner = owner or WORKER_ORIGIN
    try:
        acquired = await acquire_lock(redis, key, lock_owner, ttl=_PUBLISH_LOCK_TTL)
    except Exception as exc:
        if config.workers > 1:
            raise HTTPException(status_code=503, detail="Publication lock unavailable") from None
        logger.warning("Publication lock unavailable; using local claim only (%s)",
                       type(exc).__name__)
        return None
    if not acquired:
        raise HTTPException(status_code=409, detail=conflict_detail)
    return redis


def _start_lock_renewal(redis, report_id: str, owner: Optional[str] = None):
    if redis is None:
        return None
    key = _publish_lock_key(report_id)
    lock_owner = owner or WORKER_ORIGIN

    async def _renew_loop():
        while True:
            await asyncio.sleep(_PUBLISH_RENEW_SECONDS)
            if not await renew_lock(redis, key, lock_owner, ttl=_PUBLISH_LOCK_TTL):
                return

    return asyncio.create_task(_renew_loop())


async def _cancel_lock_renewal(task):
    if task is None:
        return
    if not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


async def _release_publication_lock(redis, report_id: str, owner: Optional[str] = None):
    if redis is None or not report_id:
        return
    await release_lock(redis, _publish_lock_key(report_id), owner or WORKER_ORIGIN)


def _validate_publication_fixes(fixes) -> bool:
    if not isinstance(fixes, list) or not fixes:
        return False
    for fix in fixes:
        if not isinstance(fix, dict):
            return False
        for key in ('target_file', 'original_code', 'suggested_code'):
            if not isinstance(fix.get(key), str) or not fix[key].strip():
                return False
        if 'explanation' in fix and not isinstance(fix.get('explanation'), str):
            return False
        line_number = fix.get('line_number')
        if line_number is not None and (
                not isinstance(line_number, int) or isinstance(line_number, bool)
                or line_number < 1):
            return False
    return True


def _publication_payload(report_id, user_id, registration, fixes, branch_name, commit_message):
    payload = {
        'kind': PUBLISH_JOB_KIND,
        'user_id': user_id,
        'report_id': report_id,
        'branch_name': branch_name,
        'commit_message': commit_message,
        'base_branch': registration.base_branch or 'main',
        'registration_target': _publication_target(registration),
    }
    if report_id is None:
        normalized = []
        for fix in fixes:
            item = {
                'target_file': fix['target_file'],
                'original_code': fix['original_code'],
                'suggested_code': fix['suggested_code'],
            }
            if 'explanation' in fix:
                item['explanation'] = fix['explanation']
            if fix.get('line_number') is not None:
                item['line_number'] = fix['line_number']
            normalized.append(item)
        payload['fixes'] = normalized
    encoded = json.dumps(payload, ensure_ascii=True, separators=(',', ':'),
                         sort_keys=True, default=str).encode('utf-8')
    if len(encoded) > config.max_request_bytes:
        raise HTTPException(status_code=400, detail='Publication payload exceeds limits')
    return payload


class _JobContext:
    def __init__(self, job, store):
        self.job_id = job.job_id
        self.owner = job.lease_owner
        self.store = store
        self.progress = dict(job.progress)
        self.lease_lost = False

    def ensure_lease(self) -> bool:
        if self.lease_lost:
            return False
        try:
            renewed = self.store.renew_lease(self.job_id, self.owner, JOB_LEASE_SECONDS)
        except Exception as exc:
            logger.warning("Job lease fence failed: %s", type(exc).__name__)
            self.lease_lost = True
            return False
        if not renewed:
            self.lease_lost = True
            return False
        return True

    def persist_progress(self, progress: dict) -> bool:
        if self.lease_lost:
            return False
        try:
            updated = self.store.set_progress(self.job_id, self.owner, progress)
        except Exception:
            raise
        if not updated:
            self.lease_lost = True
            return False
        self.progress = dict(progress)
        return True

    def merge_expected(self, state: dict) -> bool:
        if self.lease_lost:
            raise PublicationCheckpointError('Publication checkpoint failed')
        states = self.progress.get('states')
        states = list(states) if isinstance(states, list) else []
        if state not in states:
            states.append(state)
        states = states[-8:]
        merged = dict(self.progress)
        merged['states'] = states
        if not self.persist_progress(merged):
            raise PublicationCheckpointError('Publication checkpoint failed')
        return True


async def _execute_publication_payload(payload: dict, *, context: _JobContext) -> dict:
    if not isinstance(payload, dict):
        raise JobError('Invalid publication job payload', retryable=False)
    user_id = payload.get('user_id')
    report_id = payload.get('report_id')
    branch_name = payload.get('branch_name')
    commit_message = payload.get('commit_message')
    base_branch = payload.get('base_branch')
    if not all(isinstance(value, str) and value for value in (user_id, branch_name, commit_message)):
        raise JobError('Invalid publication job payload', retryable=False)
    if report_id is not None and (not isinstance(report_id, str) or not report_id):
        raise JobError('Invalid publication job payload', retryable=False)
    registration = user_registrations.get(user_id)
    repo = user_repos.get(user_id)
    if registration is None or repo is None:
        raise JobError('Registration/checkout not ready', retryable=True)
    actual_base = registration.base_branch or 'main'
    if payload.get('registration_target') != _publication_target(registration) or base_branch != actual_base:
        raise JobError('Registration changed before publication', retryable=False)
    token = registration.access_token or registration.repo_token or ''
    placeholders = {'your_github_token_here', 'your_token_here', 'changeme', ''}
    if not token or token.strip().lower() in placeholders:
        raise JobError('Publishing requires a registration token with repository write access.',
                       retryable=False)
    if branch_name == actual_base:
        raise JobError('A new review branch is required', retryable=False)
    try:
        branch_name.encode('utf-8')
    except UnicodeEncodeError:
        raise JobError('A new review branch is required', retryable=False) from None
    if report_id is not None:
        record = get_report_store().get(report_id)
        if not record or record.user_id != user_id or record.report_type != 'analysis':
            raise JobError('Analysis report not found for this service', retryable=False)
        if record.fix_status == 'pushed':
            return {'status': 'already_pushed'}
        blocker = _publication_blocker(record)
        if blocker:
            raise JobError(blocker, retryable=False)
        fixes = _stored_proposals(record)
        if not _validate_publication_fixes(fixes):
            raise JobError("No fixes provided. Expected 'fixes' array.", retryable=False)
    else:
        fixes = payload.get('fixes')
        if not _validate_publication_fixes(fixes):
            raise JobError("No fixes provided. Expected 'fixes' array.", retryable=False)

    def record_status(status, branch_url='', compare_url=''):
        if report_id:
            try:
                get_report_store().update_branch_info(
                    report_id, branch_name, branch_url, compare_url, status)
            except Exception:
                logger.exception('Could not record branch status for report %s', report_id)

    github_service = get_github_service()
    replay_state = context.progress if context.progress else None
    try:
        commit_sha = await github_service.publish_fixes(
            user_id, actual_base, branch_name, fixes, commit_message, token,
            replay_state=replay_state, on_expected=context.merge_expected)
    except PublicationCheckpointError:
        if context.lease_lost:
            return {'status': 'lease_lost'}
        raise
    except Exception as exc:
        logger.error('Review publication failed for %s: %s', user_id, type(exc).__name__)
        commit_sha = None
    if context.lease_lost or not context.ensure_lease():
        return {'status': 'lease_lost'}
    applied = len({fix['target_file'] for fix in fixes})
    if commit_sha:
        repo_url = _normalize_repo_url(registration.repo_url)
        branch_url = compare_url = ''
        if re.fullmatch(r'github\.com/[\w.-]+/[\w.-]+', repo_url):
            branch_url = f"https://{repo_url}/tree/{quote(branch_name)}"
            compare_url = f"https://{repo_url}/compare/{quote(actual_base)}...{quote(branch_name)}"
        record_status('pushed', branch_url, compare_url)
        logger.info('Review branch pushed for %s: %s', user_id, branch_url or branch_name)
        if not context.progress.get('notify_started'):
            merged = dict(context.progress)
            merged['notify_started'] = True
            if not context.persist_progress(merged):
                return {'status': 'lease_lost'}
            if not context.ensure_lease():
                return {'status': 'lease_lost'}
            await manager.broadcast_dashboard({
                "type": "fix",
                "report_id": report_id,
                "fix_status": "pushed",
                "message": f"[{user_id}] Fix pushed: {branch_name} ({applied} file(s) modified)",
                "user_id": user_id,
                "branch_url": branch_url,
                "compare_url": compare_url,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
            cfg = get_config()
            to_email = registration.notification_email or registration.email or cfg.email.admin_email
            if cfg.email.enable_notifications and to_email:
                email_service = get_email_service()
                links = (f'<p><a href="{compare_url}">Review changes and create PR</a></p>'
                         f'<p><a href="{branch_url}">View branch</a></p>') if compare_url else ''
                try:
                    await email_service.send_generic_email(
                        to_email=to_email,
                        subject=f"AutoCure review branch published: {branch_name}",
                        html_body=f"""
                        <h2>AutoCure review branch published</h2>
                        <p>Your requested changes are ready for review.</p>
                        <ul>
                            <li><strong>Branch:</strong> {escape(branch_name)}</li>
                            <li><strong>Commit:</strong> {commit_sha[:8]}</li>
                            <li><strong>Files Modified:</strong> {applied}</li>
                        </ul>
                        {links}
                        """,
                    )
                except Exception as exc:
                    logger.warning("Fix notification failed: %s", type(exc).__name__)
        return {'status': 'pushed', 'branch_url': branch_url, 'compare_url': compare_url}
    record_status('failed')
    logger.error(f"Push failed for {user_id} branch {branch_name}")
    if not context.progress.get('notify_started'):
        merged = dict(context.progress)
        merged['notify_started'] = True
        if not context.persist_progress(merged):
            return {'status': 'lease_lost'}
        if not context.ensure_lease():
            return {'status': 'lease_lost'}
        await manager.broadcast_dashboard({
            "type": "fix",
            "report_id": report_id,
            "fix_status": "failed",
            "message": f"[{user_id}] Fix commit/push failed for {branch_name}",
            "user_id": user_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
    return {'status': 'failed'}


def _resolve_eligible_job_registration(user_id: str, target: str):
    current = user_registrations.get(user_id)
    if current is None:
        return None, 'registration_changed'
    if _job_registration_target(current) != target:
        return None, 'registration_changed'
    return current, ''


def _save_review_job_report(job, user_id, title, repository, review, email_service):
    try:
        return _save_review(
            user_id, title, repository, review, email_service,
            report_id=_job_report_id(job),
        )
    except ValueError as exc:
        if str(exc) == 'Report ID conflict':
            raise JobError('Report ID conflict', retryable=False) from None
        raise


async def _execute_analysis_payload(job, *, context: _JobContext) -> dict:
    payload = _normalize_stored_job_payload(ANALYSIS_JOB_KIND, job.payload)
    user_id = payload['user_id']
    target = payload['registration_target']
    current = user_registrations.get(user_id)
    if target == '':
        if current is not None:
            return {'status': 'skipped', 'reason': 'registration_changed'}
    else:
        if current is None or _job_registration_target(current) != target:
            return {'status': 'skipped', 'reason': 'registration_changed'}

    existing = _existing_job_report(job, user_id, 'analysis')
    if existing is not None:
        return {'status': 'completed', 'report_id': existing.report_id,
                'resumed': True}
    try:
        entry = LogEntry.model_validate(payload['log_entry'])
    except Exception:
        raise JobError('Invalid job payload', retryable=False) from None
    metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
    trace_id = payload.get('trace_id') or metadata.get('trace_id')
    request_id = payload.get('request_id') or metadata.get('request_id')
    previous = None
    if isinstance(trace_id, str) or isinstance(request_id, str):
        _rid, _tid, _sid, previous = bind_trace_context(
            request_id if isinstance(request_id, str) else None,
            trace_id if isinstance(trace_id, str) else None,
        )
    try:
        try:
            with tracked_span("analysis", {"kind": "analysis"}):
                result = await analyze_error(user_id, entry, report_id=_job_report_id(job))
        except Exception:
            observe_analysis("failed")
            raise
    finally:
        if previous is not None:
            reset_request_context(previous)
    if not isinstance(result, dict):
        observe_analysis("skipped")
        return {'status': 'skipped', 'reason': 'analysis_no_result'}
    status = result.get('status')
    if status == 'completed':
        observe_analysis("completed")
        report_id = result.get('report_id') or _job_report_id(job)
        return {'status': 'completed', 'report_id': report_id}
    if status == 'skipped':
        observe_analysis("skipped")
        reason = result.get('reason')
        if not isinstance(reason, str) or not reason:
            reason = 'analysis_skipped'
        return {'status': 'skipped', 'reason': reason}
    observe_analysis("failed")
    existing = _existing_job_report(job, user_id, 'analysis')
    if existing is not None:
        return {'status': 'completed', 'report_id': existing.report_id,
                'resumed': True}
    retryable = result.get('retryable', True) if status == 'failed' else True
    if not isinstance(retryable, bool):
        retryable = True
    raise JobError('Analysis failed', retryable=retryable)


async def _execute_review_branch_payload(job, *, context: _JobContext) -> dict:
    payload = _normalize_stored_job_payload(REVIEW_BRANCH_JOB_KIND, job.payload)
    user_id = payload['user_id']
    branch = payload['branch']
    base_branch = payload['base_branch']
    registration, reason = _resolve_eligible_job_registration(
        user_id, payload['registration_target'])
    if reason:
        return {'status': 'skipped', 'reason': reason}
    existing = _existing_job_report(job, user_id, 'review')
    if existing is not None:
        return {'status': 'completed', 'report_id': existing.report_id,
                'resumed': True}
    token = registration.access_token or registration.repo_token or ''
    if not token:
        raise JobError('No GitHub token available', retryable=False)
    github_service = get_github_service()
    email_service = get_email_service()
    host, owner, repo_name = github_service._parse_repo_url(registration.repo_url)
    diff = await github_service.get_branch_diff(
        owner, repo_name, branch, base_branch, token)
    if not diff:
        return {'status': 'skipped', 'reason': 'no_diff'}
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    pr_info = PRInfo(
        pr_id=f"branch-{branch}",
        pr_number=0,
        title=f"Branch Review: {branch}",
        description=f"Auto-review of branch '{branch}' against '{base_branch}'",
        source_branch=branch,
        target_branch=base_branch,
        author=diff.get("author", "") if isinstance(diff, dict) else "",
        repo_url=registration.repo_url,
    )
    review_result = await _review_changes(
        registration, diff, pr_info, base_branch, branch)
    if review_result is None:
        return {'status': 'skipped',
                'reason': _registration_skip_reason(user_id, registration)
                or 'review_unavailable'}
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    report_id = _save_review_job_report(
        job, user_id, pr_info.title, f'{owner}/{repo_name}', review_result,
        email_service)
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    await _notify_review(registration, review_result, email_service)
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    await manager.broadcast_dashboard({
        "type": "review_complete",
        "message": f"[{user_id}] Branch review: {branch} (score: {review_result.overall_score})",
        "user_id": user_id,
        "report_id": report_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })
    logger.info("Branch review completed for user %s", user_id)
    return {'status': 'completed', 'report_id': report_id,
            'score': review_result.overall_score}


async def _execute_review_pr_payload(job, *, context: _JobContext) -> dict:
    payload = _normalize_stored_job_payload(REVIEW_PR_JOB_KIND, job.payload)
    user_id = payload['user_id']
    registration, reason = _resolve_eligible_job_registration(
        user_id, payload['registration_target'])
    if reason:
        return {'status': 'skipped', 'reason': reason}
    existing = _existing_job_report(job, user_id, 'review')
    if existing is not None:
        return {'status': 'completed', 'report_id': existing.report_id,
                'resumed': True}
    try:
        pr_info = PRInfo.model_validate(payload['pr'])
    except Exception:
        raise JobError('Invalid job payload', retryable=False) from None
    github_service = get_github_service()
    email_service = get_email_service()
    token = registration.access_token or registration.repo_token or ""
    pr_diff = await github_service.get_pr_diff(registration, pr_info.pr_number)
    if not pr_diff:
        return {'status': 'skipped', 'reason': 'no_diff'}
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    review_result = await _review_changes(
        registration, pr_diff, pr_info, pr_info.target_branch,
        pr_info.source_branch)
    if review_result is None:
        return {'status': 'skipped',
                'reason': _registration_skip_reason(user_id, registration)
                or 'review_unavailable'}
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    try:
        host, owner, repo_name = github_service._parse_repo_url(registration.repo_url)
        marker = _review_comment_marker("pr", str(pr_info.pr_number))
        comment_md = _build_github_review_markdown(
            review_result,
            scope="PR",
            scope_value=f"#{pr_info.pr_number}",
            marker=marker,
        )
        comment_result = await github_service.post_pr_comment(
            owner=owner,
            repo_name=repo_name,
            pr_number=pr_info.pr_number,
            token=token,
            body=comment_md,
            dedupe_marker=marker,
        )
        if comment_result.get("ok") and comment_result.get("url"):
            review_result.github_comment_url = comment_result["url"]
    except Exception as cmt_err:
        logger.warning("Failed to post PR comment: %s", type(cmt_err).__name__)
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    report_id = _save_review_job_report(
        job, user_id, f'PR Review: #{pr_info.pr_number}', registration.repo_url,
        review_result, email_service)
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    await _notify_review(registration, review_result, email_service)
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    await manager.send_message(user_id, WebSocketMessage(
        type="review_complete",
        user_id=user_id,
        payload={
            "pr_number": pr_info.pr_number,
            "report_id": report_id,
            "score": review_result.overall_score,
            "approved": review_result.approved,
            "comments_count": len(review_result.comments),
            "summary": review_result.summary[:200],
        },
    ))
    logger.info("PR review completed for user %s", user_id)
    return {'status': 'completed', 'report_id': report_id}


async def _execute_review_commit_payload(job, *, context: _JobContext) -> dict:
    payload = _normalize_stored_job_payload(REVIEW_COMMIT_JOB_KIND, job.payload)
    user_id = payload['user_id']
    registration, reason = _resolve_eligible_job_registration(
        user_id, payload['registration_target'])
    if reason:
        return {'status': 'skipped', 'reason': reason}
    existing = _existing_job_report(job, user_id, 'review')
    if existing is not None:
        return {'status': 'completed', 'report_id': existing.report_id,
                'resumed': True}
    repo_url = payload['repo_url']
    ref = payload['ref']
    before_sha = payload['before_sha']
    commit_sha = payload['commit_sha']
    commit_msg = payload['commit_message']
    author = payload['author']
    github_service = get_github_service()
    email_service = get_email_service()
    token = (registration.access_token or registration.repo_token
             or github_service.default_token or "")
    placeholders = {"your_github_token_here", "your_token_here", "changeme", ""}
    if not token or token.strip().lower() in placeholders:
        raise JobError('No GitHub token available', retryable=False)
    host, owner, repo_name = github_service._parse_repo_url(repo_url)
    commit_diff = None
    if owner and repo_name:
        commit_diff = await github_service.get_commit_diff(
            owner, repo_name, commit_sha, token)
    if not commit_diff:
        return {'status': 'skipped', 'reason': 'no_diff'}
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    branch = ref.replace("refs/heads/", "") if ref.startswith("refs/heads/") else ref
    pr_info = PRInfo(
        pr_id=commit_sha[:8],
        pr_number=0,
        title=f"Commit: {commit_msg[:80]}",
        description=commit_msg,
        source_branch=branch,
        target_branch=branch,
        author=author,
        repo_url=repo_url,
    )
    review_result = await _review_changes(
        registration, commit_diff, pr_info, before_sha, commit_sha)
    if review_result is None:
        return {'status': 'skipped',
                'reason': _registration_skip_reason(user_id, registration)
                or 'review_unavailable'}
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    try:
        marker = _review_comment_marker("commit", commit_sha)
        commit_comment = _build_github_review_markdown(
            review_result,
            scope="Commit",
            scope_value=commit_sha[:8],
            marker=marker,
        )
        comment_result = await github_service.post_commit_comment(
            owner=owner,
            repo_name=repo_name,
            commit_sha=commit_sha,
            token=token,
            body=commit_comment,
            dedupe_marker=marker,
        )
        if comment_result.get("ok") and comment_result.get("url"):
            review_result.github_comment_url = comment_result["url"]
    except Exception as cmt_err:
        logger.warning("Failed to post commit comment: %s", type(cmt_err).__name__)
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    report_id = _save_review_job_report(
        job, user_id, f'Code Review: {commit_msg[:60]}', repo_url,
        review_result, email_service)
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    await _notify_review(registration, review_result, email_service)
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    await manager.broadcast_dashboard({
        "type": "review_complete",
        "message": f"[{user_id}] Commit review: {commit_msg[:80]} (score: {review_result.overall_score})",
        "user_id": user_id,
        "report_id": report_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })
    logger.info("Commit review completed for user %s", user_id)
    return {'status': 'completed', 'report_id': report_id}


async def _execute_checkout_attach_payload(job, *, context: _JobContext) -> dict:
    payload = _normalize_stored_job_payload(CHECKOUT_ATTACH_JOB_KIND, job.payload)
    user_id = payload['user_id']
    registration, reason = _resolve_eligible_job_registration(
        user_id, payload['registration_target'])
    if reason:
        return {'status': 'skipped', 'reason': reason}
    outcome = await _try_attach_registered_checkout(registration)
    if outcome.status in ('attached', 'existing'):
        if outcome.status == 'attached' and payload.get('broadcast') is True:
            try:
                await manager.broadcast_dashboard({
                    "type": "connection",
                    "message": f"Repository cloned for {user_id}",
                    "user_id": user_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
            except Exception:
                pass
        logger.info("Checkout attach completed for user %s", user_id)
        return {'status': 'completed', 'outcome': outcome.status}
    if outcome.status == 'skipped_identity':
        return {'status': 'skipped',
                'reason': _registration_skip_reason(user_id, registration)
                or 'registration_changed'}
    if outcome.status == 'deferred':
        raise JobDeferred(CHECKOUT_ATTACH_DEFER_SECONDS)
    raise JobError('Checkout attach failed', retryable=True)


async def _pull_checkout_job_outcome(registration: UserRegistration) -> str:
    uid = registration.user_id
    if user_registrations.get(uid) is not registration:
        return 'skipped_identity'

    async def operation():
        if user_registrations.get(uid) is not registration:
            return 'skipped_identity'
        try:
            success = await get_github_service().pull_repository(
                uid, token=registration.repo_token)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Repository pull failed for %s: %s",
                           truncate_text(uid, 128), type(exc).__name__)
            return False
        return bool(success) and user_registrations.get(uid) is registration

    result = await _run_checkout_operation(uid, operation)
    if result is _CHECKOUT_DEFERRED:
        return 'deferred'
    if isinstance(result, str) and result == 'skipped_identity':
        return 'skipped_identity'
    if result:
        return 'pulled' if user_registrations.get(uid) is registration else 'skipped_identity'
    if user_registrations.get(uid) is not registration:
        return 'skipped_identity'
    return 'not_applied'


async def _execute_checkout_pull_payload(job, *, context: _JobContext) -> dict:
    payload = _normalize_stored_job_payload(CHECKOUT_PULL_JOB_KIND, job.payload)
    user_id = payload['user_id']
    reason_value = payload['reason']
    registration, reason = _resolve_eligible_job_registration(
        user_id, payload['registration_target'])
    if reason:
        return {'status': 'skipped', 'reason': reason}
    repo_info = user_repos.get(user_id)
    if repo_info is None or not repo_info.local_path:
        if reason_value == 'periodic':
            raise JobDeferred(CHECKOUT_ATTACH_DEFER_SECONDS)
        return {'status': 'skipped', 'reason': 'not_attached'}
    commit = repo_info.latest_commit or 'head'
    outcome = await _pull_checkout_job_outcome(registration)
    if outcome == 'deferred':
        reason = _registration_skip_reason(user_id, registration)
        if reason:
            return {'status': 'skipped', 'reason': reason}
        raise JobDeferred(CHECKOUT_ATTACH_DEFER_SECONDS)
    if outcome == 'skipped_identity':
        return {'status': 'skipped',
                'reason': _registration_skip_reason(user_id, registration)
                or 'registration_changed'}
    if outcome == 'not_applied':
        reason = _registration_skip_reason(user_id, registration)
        if reason:
            return {'status': 'skipped', 'reason': reason}
        return {'status': 'skipped', 'reason': 'pull_not_applied'}
    if outcome != 'pulled':
        reason = _registration_skip_reason(user_id, registration)
        if reason:
            return {'status': 'skipped', 'reason': reason}
        return {'status': 'skipped', 'reason': 'pull_not_applied'}
    reason = _registration_skip_reason(user_id, registration)
    if reason:
        return {'status': 'skipped', 'reason': reason}
    if user_repos.get(user_id) is not repo_info:
        return {'status': 'skipped', 'reason': 'pull_not_applied'}
    try:
        from utils.cache import delete_cached
        await delete_cached(f"ast:repo:{user_id}:{commit}")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Pull cache invalidation failed for %s: %s",
                       truncate_text(user_id, 128), type(exc).__name__)
    logger.info("Checkout pull completed for user %s", user_id)
    return {'status': 'completed', 'pull': 'pulled'}


async def _execute_nonpublication_payload(job, *, context: _JobContext) -> dict:
    handlers = {
        ANALYSIS_JOB_KIND: _execute_analysis_payload,
        REVIEW_BRANCH_JOB_KIND: _execute_review_branch_payload,
        REVIEW_PR_JOB_KIND: _execute_review_pr_payload,
        REVIEW_COMMIT_JOB_KIND: _execute_review_commit_payload,
        CHECKOUT_ATTACH_JOB_KIND: _execute_checkout_attach_payload,
        CHECKOUT_PULL_JOB_KIND: _execute_checkout_pull_payload,
    }
    handler = handlers.get(job.kind)
    if handler is None:
        raise JobError('Unsupported job kind', retryable=False)
    return await handler(job, context=context)


async def _execute_claimed_job(job, *, mode: str, route_lock_resources=None) -> dict:
    start = _perf_counter()
    kind = getattr(job, 'kind', '')
    status = 'failed'
    try:
        result = await _execute_claimed_job_impl(
            job, mode=mode, route_lock_resources=route_lock_resources)
        if isinstance(result, dict):
            raw = result.get('status')
            if raw in ('completed', 'skipped', 'failed', 'lease_lost'):
                status = raw
            elif kind == PUBLISH_JOB_KIND and raw in ('pushed', 'already_pushed'):
                status = 'completed'
        return result
    except asyncio.CancelledError:
        raise
    finally:
        observe_job(kind, status, _perf_counter() - start)


async def _execute_claimed_job_impl(job, *, mode: str, route_lock_resources=None) -> dict:
    store = None
    owner = getattr(job, 'lease_owner', '')
    kind = getattr(job, 'kind', '')
    is_publication = kind == PUBLISH_JOB_KIND
    retry_delays = _job_retry_delays(kind)
    context: Optional[_JobContext] = None
    handler_task: Optional[asyncio.Task] = None
    hb_task: Optional[asyncio.Task] = None

    def record_fail(error, *, retryable, result=None, retry_delays=None):
        if store is None:
            return
        extra = {}
        if result is not None:
            extra['result'] = result
        if retry_delays is not None:
            extra['retry_delays'] = retry_delays
        try:
            outcome = store.fail(job.job_id, owner, error, retryable=retryable, **extra)
        except Exception as exc:
            logger.warning("Job fail operation failed: %s", type(exc).__name__)
            return
        if not outcome:
            logger.warning("Job lease lost before failure recorded")

    try:
        store = get_job_store()
        owner = job.lease_owner
        context = _JobContext(job, store)

        async def heartbeat():
            while True:
                await asyncio.sleep(max(0.001, float(JOB_HEARTBEAT_SECONDS)))
                try:
                    renewed = store.renew_lease(job.job_id, owner, JOB_LEASE_SECONDS)
                except Exception as exc:
                    logger.warning("Job lease heartbeat failed: %s",
                                   type(exc).__name__)
                    renewed = False
                else:
                    if not renewed:
                        logger.warning("Job lease heartbeat lost ownership")
                if not renewed:
                    context.lease_lost = True
                    if handler_task is not None and not handler_task.done():
                        handler_task.cancel()
                    return

        async def runner():
            if is_publication:
                return await _execute_publication_payload(job.payload, context=context)
            return await _execute_nonpublication_payload(job, context=context)

        handler_task = asyncio.create_task(runner())
        hb_task = asyncio.create_task(heartbeat())
        try:
            try:
                result = await handler_task
            except asyncio.CancelledError:
                if context.lease_lost:
                    logger.warning("Job lease lost; abandoning attempt")
                    return {'status': 'lease_lost'}
                current = asyncio.current_task()
                if current is not None and current.cancelling() > 0:
                    try:
                        store.defer(job.job_id, owner, 0)
                    except Exception as exc:
                        logger.warning("Job defer failed: %s",
                                       type(exc).__name__)
                    raise
                cancel_error = 'Publication cancelled' if is_publication else 'Job cancelled'
                record_fail(cancel_error, retryable=False)
                if mode == 'live':
                    raise
                logger.warning("Job handler cancelled; job marked failed")
                return {'status': 'cancelled'}
            except JobDeferred as exc:
                if context.lease_lost or not context.ensure_lease():
                    logger.warning("Job lease lost; abandoning attempt")
                    return {'status': 'lease_lost'}
                try:
                    age = time.time() - float(job.created_at)
                except (TypeError, ValueError):
                    age = JOB_DEFER_TIMEOUT_SECONDS
                if age >= JOB_DEFER_TIMEOUT_SECONDS:
                    record_fail('Job deferral timeout', retryable=True,
                                retry_delays=retry_delays)
                    return {'status': 'failed'}
                try:
                    deferred = store.defer(job.job_id, owner, exc.delay)
                except Exception as defer_exc:
                    logger.warning("Job defer failed: %s", type(defer_exc).__name__)
                    return {'status': 'deferred'}
                if not deferred:
                    return {'status': 'lease_lost'}
                return {'status': 'deferred'}
            except JobError as exc:
                if exc.retryable:
                    record_fail(str(exc), retryable=True, retry_delays=retry_delays)
                else:
                    record_fail(str(exc), retryable=False)
                return {'status': 'failed'}
            except PublicationCheckpointError:
                if context.lease_lost:
                    logger.warning("Job lease lost; abandoning attempt")
                    return {'status': 'lease_lost'}
                record_fail('Publication checkpoint failed', retryable=True,
                            retry_delays=retry_delays)
                return {'status': 'failed'}
            except Exception as exc:
                if context.lease_lost:
                    logger.warning("Job lease lost; abandoning attempt")
                    return {'status': 'lease_lost'}
                logger.warning("Job executor error: %s", type(exc).__name__)
                record_fail(type(exc).__name__, retryable=True,
                            retry_delays=retry_delays)
                return {'status': 'failed'}
            if context.lease_lost:
                logger.warning("Job lease lost; abandoning attempt")
                return {'status': 'lease_lost'}
            if is_publication:
                status = result.get('status') if isinstance(result, dict) else ''
                try:
                    if status in ('pushed', 'already_pushed'):
                        completed = store.complete(job.job_id, owner, result=result)
                        if not completed:
                            logger.warning("Job lease lost before completion recorded")
                    elif status == 'lease_lost':
                        logger.warning("Job lease lost before completion")
                    else:
                        outcome = store.fail(job.job_id, owner, 'Publication failed',
                                             retryable=False, result=result)
                        if not outcome:
                            logger.warning("Job lease lost before failure recorded")
                except Exception as exc:
                    logger.warning("Job completion store failed: %s",
                                   type(exc).__name__)
                return result if isinstance(result, dict) else {'status': 'failed'}
            if not isinstance(result, dict) or result.get('status') not in (
                    'completed', 'skipped', 'failed', 'lease_lost'):
                record_fail('Invalid job result', retryable=False,
                            result=result if isinstance(result, dict) else None)
                return {'status': 'failed'}
            status = result.get('status')
            try:
                if status in ('completed', 'skipped'):
                    completed = store.complete(job.job_id, owner, result=result)
                    if not completed:
                        logger.warning("Job lease lost before completion recorded")
                elif status == 'failed':
                    outcome = store.fail(job.job_id, owner, 'Job failed',
                                         retryable=False, result=result)
                    if not outcome:
                        logger.warning("Job lease lost before failure recorded")
                else:
                    logger.warning("Job lease lost before completion")
            except Exception as exc:
                logger.warning("Job completion store failed: %s",
                               type(exc).__name__)
            return result
        finally:
            if hb_task is not None and not hb_task.done():
                hb_task.cancel()
            await asyncio.gather(hb_task, return_exceptions=True)
            if handler_task is not None and not handler_task.done():
                handler_task.cancel()
                await asyncio.gather(handler_task, return_exceptions=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Job executor error: %s", type(exc).__name__)
        if store is not None and context is not None and not context.lease_lost:
            record_fail(type(exc).__name__, retryable=True,
                        retry_delays=retry_delays)
        return {'status': 'failed'}


async def _run_claimed_publication_job(job_id, claim_owner, lock_redis, report_id,
                                       attempted):
    attempted[0] = True
    store = get_job_store()
    try:
        job = store.get(job_id)
        if job is None or job.status != 'running' or job.lease_owner != claim_owner:
            return
        try:
            await _execute_claimed_job(job, mode='live')
        except asyncio.CancelledError:
            raise
    except Exception as exc:
        logger.warning("Publication background job failed: %s", type(exc).__name__)
    finally:
        if report_id:
            await _release_publication_lock(lock_redis, report_id, claim_owner)


async def _run_claimed_job(job_id, claim_owner, attempted):
    try:
        store = get_job_store()
        job = store.get(job_id)
        if job is None or job.status != 'running' or job.lease_owner != claim_owner:
            return
        attempted[0] = True
        try:
            await _execute_claimed_job(job, mode='live')
        except asyncio.CancelledError:
            raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Background job failed: %s", type(exc).__name__)


async def _run_recovery_job(job):
    store = get_job_store()
    claim_owner = job.lease_owner
    if getattr(job, 'kind', '') != PUBLISH_JOB_KIND:
        await _execute_claimed_job(job, mode='recovery')
        return
    payload = job.payload
    report_id = payload.get('report_id') if isinstance(payload, dict) else None
    if not isinstance(report_id, str) or not report_id:
        report_id = None
    if report_id is None:
        await _execute_claimed_job(job, mode='recovery')
        return
    if _local_claim_conflict(report_id, claim_owner):
        try:
            store.defer(job.job_id, claim_owner, JOB_LOCK_RETRY_SECONDS)
        except Exception as exc:
            logger.warning("Publication job defer failed: %s", type(exc).__name__)
        return
    redis = _active_redis()
    lock_redis = None
    acquired = False
    if redis is None:
        if config.workers > 1:
            try:
                store.defer(job.job_id, claim_owner, JOB_LOCK_RETRY_SECONDS)
            except Exception as exc:
                logger.warning("Publication job defer failed: %s", type(exc).__name__)
            return
    else:
        try:
            acquired = await acquire_lock(
                redis, _publish_lock_key(report_id), claim_owner, ttl=_PUBLISH_LOCK_TTL)
        except Exception as exc:
            if config.workers > 1:
                logger.warning("Publication recovery lock unavailable (%s)",
                               type(exc).__name__)
                try:
                    store.defer(job.job_id, claim_owner, JOB_LOCK_RETRY_SECONDS)
                except Exception as defer_exc:
                    logger.warning("Publication job defer failed: %s",
                                   type(defer_exc).__name__)
                return
            logger.warning("Publication recovery lock unavailable; using local claim only (%s)",
                           type(exc).__name__)
            acquired = False
            redis = None
        if redis is not None and not acquired:
            try:
                store.defer(job.job_id, claim_owner, JOB_LOCK_RETRY_SECONDS)
            except Exception as exc:
                logger.warning("Publication job defer failed: %s", type(exc).__name__)
            return
    if acquired and redis is not None:
        lock_redis = redis
    renewal_task = None
    _local_claim_add(report_id, claim_owner)
    try:
        if lock_redis is not None:
            renewal_task = _start_lock_renewal(lock_redis, report_id, claim_owner)
        await _execute_claimed_job(job, mode='recovery')
    finally:
        await _cancel_lock_renewal(renewal_task)
        if lock_redis is not None:
            await _release_publication_lock(lock_redis, report_id, claim_owner)
        _local_claim_remove(report_id, claim_owner)


async def _job_worker_loop():
    while True:
        try:
            store = get_job_store()
            try:
                store.expire_orphans(max_age_seconds=JOB_ORPHAN_SECONDS)
            except Exception as exc:
                logger.warning("Job orphan cleanup failed: %s", type(exc).__name__)
            owner = f"{WORKER_ORIGIN}:{uuid4().hex}"
            job = store.claim_next(
                owner, JOB_LEASE_SECONDS, kinds=DURABLE_JOB_KINDS,
                scope_keys=set(user_registrations.keys()))
            if job is None:
                await asyncio.sleep(JOB_POLL_SECONDS)
                continue
            try:
                await _run_recovery_job(job)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling() > 0:
                    raise
                logger.warning("Job recovery handler cancelled")
            except Exception as exc:
                logger.warning("Job recovery handler failed: %s", type(exc).__name__)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
            logger.warning("Job worker cancelled")
        except Exception as exc:
            logger.warning("Job worker iteration failed: %s", type(exc).__name__)
            try:
                await asyncio.sleep(JOB_POLL_SECONDS)
            except asyncio.CancelledError:
                raise


class _PublicationResponse(JSONResponse):
    """Hold a report through both response delivery and its background job."""

    def __init__(self, content: dict, report_id: Optional[str], background: BackgroundTasks,
                 *, lock_redis=None, renewal_task=None, lock_owner: Optional[str] = None,
                 job_id: Optional[str] = None, job_owner: Optional[str] = None,
                 job_attempted=None):
        super().__init__(content, background=background)
        self.report_id = report_id
        self.lock_redis = lock_redis
        self.renewal_task = renewal_task
        self.lock_owner = lock_owner or WORKER_ORIGIN
        self.job_id = job_id
        self.job_owner = job_owner
        self.job_attempted = job_attempted
        # The endpoint has not yielded since checking the report and its status.
        if report_id:
            _local_claim_add(report_id, lock_owner if lock_owner is not None else None)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await _cancel_lock_renewal(self.renewal_task)
                if self.report_id:
                    await _release_publication_lock(
                        self.lock_redis, self.report_id, self.lock_owner)
                if (self.job_id and self.job_owner and self.job_attempted is not None
                        and not (self.job_attempted[0] if isinstance(self.job_attempted, list)
                                 else self.job_attempted)):
                    try:
                        get_job_store().cancel(self.job_id, self.job_owner)
                    except Exception as exc:
                        logger.warning("Publication job cancellation failed: %s",
                                       type(exc).__name__)
            finally:
                # A failed send skips Starlette's background tasks entirely.
                if self.report_id:
                    _local_claim_remove(self.report_id, self.lock_owner)


@_jobs.post("/api/v1/repo/{user_id}/apply-fix")
@_jobs.post("/api/v1/fix/apply/{user_id}")
async def apply_fix_proposal(user_id: str, request: Request, background_tasks: BackgroundTasks):
    """
    Queue an explicit review branch from stored proposals or a submitted batch.
    A queued response means the request was accepted. Publication runs in the background.

    Pass {"report_id": "abc123def456"} for a saved proposal. Concurrent requests
    for the same report and repeat requests after success return HTTP 409.
    For an independent batch, use the following request body.
    {
        "fixes": [
            {
                "target_file": "src/server.js",
                "original_code": "old code...",
                "suggested_code": "new code...",
                "explanation": "Fix description"
            }
        ],
        "branch_name": "optional-custom-branch-name",
        "commit_message": "optional custom commit message"
    }
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    registration = _job_registration(request)
    if user_id not in user_repos:
        raise HTTPException(status_code=404, detail="Checkout not ready. Check the registration and sync the repository.")

    fixes = body.get('fixes') if isinstance(body, dict) else None
    report_id = body.get('report_id') if isinstance(body, dict) else None
    if report_id is not None:
        if not isinstance(report_id, str) or not report_id or 'fixes' in body:
            raise HTTPException(status_code=400, detail='Provide a report ID or a fixes array')
        record = get_report_store().get(report_id)
        if not record or record.user_id != user_id or record.report_type != 'analysis':
            raise HTTPException(status_code=404, detail='Analysis report not found for this service')
        if record.fix_status == 'pushed':
            raise HTTPException(status_code=409, detail='This report already has a review branch')
        if _active_publication_job_or_raise(report_id) is not None:
            raise HTTPException(status_code=409, detail='This report is already being published')
        if report_id in _publishing_reports:
            raise HTTPException(status_code=409, detail='This report is already being published')
        blocker = _publication_blocker(record)
        if blocker:
            raise HTTPException(status_code=409, detail=blocker)
        fixes = _stored_proposals(record)
    if not isinstance(fixes, list) or not fixes:
        raise HTTPException(status_code=400, detail="No fixes provided. Expected 'fixes' array.")
    if not _validate_publication_fixes(fixes):
        raise HTTPException(status_code=400, detail='Each fix requires a file, original code and suggested code')

    token = registration.access_token or registration.repo_token or ""
    _placeholders = {"your_github_token_here", "your_token_here", "changeme", ""}
    if not token or token.strip().lower() in _placeholders:
        raise HTTPException(status_code=400, detail="Publishing requires a registration token with repository write access.")

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    branch_name = body.get("branch_name", "") or f"autocure/fix-{report_id or ts}"
    if not isinstance(branch_name, str) or branch_name == registration.base_branch:
        raise HTTPException(status_code=400, detail='A new review branch is required')
    try:
        branch_name.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(status_code=400, detail='A new review branch is required') from None
    commit_message = body.get("commit_message", "") or f"AutoCure: Apply {len(fixes)} fix(es)\n\nAutomatically generated by the Self-Healing System."
    if not isinstance(commit_message, str):
        raise HTTPException(status_code=400, detail='Expected a text commit message')

    payload = _publication_payload(
        report_id, user_id, registration, fixes, branch_name, commit_message)
    claim_owner = f"{WORKER_ORIGIN}:{uuid4().hex}"

    lock_redis = None
    renewal_task = None
    job_id = None
    claimed = False
    if report_id is not None:
        lock_redis = await _acquire_publication_lock(
            report_id, conflict_detail='This report is already being published',
            owner=claim_owner)
    try:
        if report_id is not None:
            record = get_report_store().get(report_id)
            if not record or record.user_id != user_id or record.report_type != 'analysis':
                raise HTTPException(status_code=404, detail='Analysis report not found for this service')
            if record.fix_status == 'pushed':
                raise HTTPException(status_code=409, detail='This report already has a review branch')
            if _active_publication_job_or_raise(report_id) is not None:
                raise HTTPException(status_code=409, detail='This report is already being published')
            if report_id in _publishing_reports:
                raise HTTPException(status_code=409, detail='This report is already being published')
            blocker = _publication_blocker(record)
            if blocker:
                raise HTTPException(status_code=409, detail=blocker)
            fixes = _stored_proposals(record)
            if not isinstance(fixes, list) or not fixes:
                raise HTTPException(status_code=400, detail="No fixes provided. Expected 'fixes' array.")
            if not _validate_publication_fixes(fixes):
                raise HTTPException(status_code=400, detail='Each fix requires a file, original code and suggested code')

        try:
            job = get_job_store().enqueue_claimed(
                PUBLISH_JOB_KIND, payload, subject_id=report_id or '',
                scope_key=user_id, max_attempts=JOB_MAX_ATTEMPTS,
                owner=claim_owner, lease_seconds=JOB_LEASE_SECONDS)
        except Exception as exc:
            logger.warning("Publication queue enqueue failed: %s", type(exc).__name__)
            raise HTTPException(status_code=503,
                                detail='Publication queue unavailable') from None
        job_id = job.job_id
        if report_id is not None:
            _local_claim_add(report_id, claim_owner)
            claimed = True
            renewal_task = _start_lock_renewal(lock_redis, report_id, claim_owner)
        attempted = [False]
        background_tasks.add_task(
            _run_claimed_publication_job, job_id, claim_owner, lock_redis,
            report_id, attempted)
        return _PublicationResponse({
            "status": "queued",
            "message": f"Applying {len(fixes)} fix(es) to branch '{branch_name}'",
            "branch_name": branch_name,
            "fixes_count": len(fixes),
        }, report_id, background_tasks, lock_redis=lock_redis,
            renewal_task=renewal_task, lock_owner=claim_owner, job_id=job_id,
            job_owner=claim_owner, job_attempted=attempted)
    except BaseException:
        await _cancel_lock_renewal(renewal_task)
        if job_id:
            try:
                get_job_store().cancel(job_id, claim_owner)
            except Exception as exc:
                logger.warning("Publication job cancellation failed: %s",
                               type(exc).__name__)
        await _release_publication_lock(lock_redis, report_id, claim_owner)
        if claimed and report_id:
            _local_claim_remove(report_id, claim_owner)
        raise


@app.get("/api/v1/repo/{user_id}/branches")
async def list_repo_branches(user_id: str):
    """List remote branches for a user's repository."""
    if user_id not in user_registrations:
        raise HTTPException(status_code=404, detail="User not found")

    registration = user_registrations[user_id]
    token = registration.access_token or registration.repo_token or ""
    if not token:
        raise HTTPException(status_code=400, detail="No GitHub token available")

    github_service = get_github_service()
    branches = await github_service.list_remote_branches(user_id, token)
    return {"user_id": user_id, "branches": branches}


async def _review_changes(registration: UserRegistration, diff: dict, pr_info: PRInfo,
                          base_ref: str, head_ref: str):
    """Review a downloaded diff only while the service still owns this registration."""
    uid = registration.user_id
    if user_registrations.get(uid) is not registration:
        return None
    repo = user_repos.get(uid)
    if repo and repo.local_path:
        await _pull_registered_checkout(registration)
    else:
        outcome = await _try_attach_registered_checkout(registration)
        if outcome.status in ('attached', 'existing'):
            repo = outcome.info
        else:
            if outcome.status in ('deferred', 'failed'):
                _schedule_checkout_attach(registration)
            repo = None
    if user_registrations.get(uid) is not registration:
        return None
    review = await get_ai_analyzer().review_pull_request(
        diff, pr_info, user_id=uid, repo_path=str(repo.local_path) if repo else '',
        base_ref=base_ref, head_ref=head_ref,
    )
    return review if user_registrations.get(uid) is registration else None


def _save_review(user_id, title, repository, review, email_service, *,
                 report_id: Optional[str] = None):
    if report_id is not None:
        report_id = validate_report_id(report_id)
        existing = get_report_store().get(report_id)
        if existing is not None:
            if existing.user_id != user_id or existing.report_type != 'review':
                raise ValueError('Report ID conflict')
            return existing.report_id
    path = REPORTS_DIR / f'review_{uuid4().hex}.html'
    return save_html_report(
        path, email_service._build_review_email(review), report_type='review', user_id=user_id,
        error_type=title, severity=review.overall_assessment or 'comment',
        confidence=min(review.overall_score / 100, 1.0), root_cause=review.summary[:500],
        source_file=repository,
        report_id=report_id,
    )


async def _notify_review(registration: UserRegistration, review, email_service):
    config = get_config().email
    recipient = registration.notification_email or registration.email or config.admin_email
    if not config.enable_notifications or not recipient:
        return
    try:
        if not await email_service.send_code_review_email(to_email=recipient, review=review):
            logger.warning("Review notification was not sent")
    except Exception as exc:
        # The saved review is still available through the dashboard and WS.
        logger.warning("Review notification failed: %s", type(exc).__name__)


@_jobs.post("/api/v1/review/{user_id}/branch")
async def review_branch(user_id: str, request: Request, background_tasks: BackgroundTasks):
    """Trigger a code review for a specific branch (compared against base branch)."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    branch = body.get('branch') if isinstance(body, dict) else None
    if not isinstance(branch, str) or not branch.strip():
        raise HTTPException(status_code=400, detail="'branch' is required")

    registration = _job_registration(request)
    base_branch = body.get("base_branch", "") or registration.base_branch or "main"
    token = registration.access_token or registration.repo_token or ""
    if not token:
        raise HTTPException(status_code=400, detail="No GitHub token available")

    try:
        payload = _normalize_job_payload(
            REVIEW_BRANCH_JOB_KIND,
            {
                'user_id': user_id,
                'registration_target': _job_registration_target(registration),
                'branch': branch,
                'base_branch': base_branch,
            },
            truncate=True,
        )
    except Exception as exc:
        raise HTTPException(status_code=400,
                            detail=_job_payload_error_detail(exc)) from None
    claim_owner = _new_job_owner()
    try:
        job = get_job_store().enqueue_claimed(
            REVIEW_BRANCH_JOB_KIND, payload,
            subject_id=_job_subject_id(REVIEW_BRANCH_JOB_KIND, payload),
            scope_key=user_id, idempotency_key=None,
            owner=claim_owner, lease_seconds=JOB_LEASE_SECONDS,
            max_attempts=JOB_MAX_ATTEMPTS)
    except Exception as exc:
        logger.warning("Review branch enqueue failed for %s: %s",
                       truncate_text(user_id, 128), type(exc).__name__)
        raise HTTPException(status_code=503, detail="Job queue unavailable") from None
    _schedule_claimed_job(background_tasks, job, claim_owner)
    return {
        "status": "queued",
        "message": f"Code review started for branch '{branch}' vs '{base_branch}'",
        "branch": branch,
        "base_branch": base_branch,
    }


# ============================================================================
# REST API Endpoints - Code Review
# ============================================================================

@_jobs.post("/api/v1/review/{user_id}/pr")
async def review_pull_request(user_id: str, request: Request, pr_info: PRInfo, background_tasks: BackgroundTasks):
    """Trigger a code review for a pull request."""
    registration = _job_registration(request)
    try:
        body = getattr(request, "_body", None)
        if body is not None:
            try:
                raw = json.loads(body)
            except Exception:
                raw = None
            if isinstance(raw, dict):
                raw_number = raw.get("pr_number")
                if isinstance(raw_number, bool) or not isinstance(raw_number, int):
                    raise ValueError("Invalid job payload")
        return _queue_pr_review(registration, pr_info, background_tasks)
    except HTTPException:
        raise
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=400,
                                detail=_job_payload_error_detail(exc)) from None
        raise


def _queue_pr_review(registration: UserRegistration, pr_info: PRInfo,
                     background_tasks: BackgroundTasks, *, idempotency_key=None):
    user_id = registration.user_id
    payload = _normalize_job_payload(
        REVIEW_PR_JOB_KIND,
        {
            'user_id': user_id,
            'registration_target': _job_registration_target(registration),
            'pr': pr_info.model_dump(mode='json'),
        },
        truncate=True,
    )
    claim_owner = _new_job_owner()
    try:
        job = get_job_store().enqueue_claimed(
            REVIEW_PR_JOB_KIND, payload,
            subject_id=_job_subject_id(REVIEW_PR_JOB_KIND, payload),
            scope_key=user_id, idempotency_key=idempotency_key,
            owner=claim_owner, lease_seconds=JOB_LEASE_SECONDS,
            max_attempts=JOB_MAX_ATTEMPTS)
    except Exception as exc:
        logger.warning("PR review enqueue failed for %s: %s",
                       truncate_text(user_id, 128), type(exc).__name__)
        raise HTTPException(status_code=503, detail="Job queue unavailable") from None
    _schedule_claimed_job(background_tasks, job, claim_owner)
    return {
        "status": "queued",
        "message": f"Code review started for PR #{pr_info.pr_number}",
        "pr_number": pr_info.pr_number,
    }


app.include_router(_jobs)


def _normalize_repo_url(url: str) -> str:
    """Normalize a GitHub repo URL for comparison.
    Strips protocol, trailing slashes, and .git suffix.
    Returns lowercase 'github.com/owner/repo'."""
    url = url.strip().lower()
    for prefix in ("https://", "http://", "git://", "ssh://git@", "git@"):
        if url.startswith(prefix):
            url = url[len(prefix):]
    url = url.replace(":", "/", 1) if ":" in url.split("/", 1)[0] else url
    url = url.rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    return url


def _find_user_by_repo_url(repo_url: str) -> Optional[str]:
    """Find a registered user_id whose repo_url matches the given URL.
    Prefers users that have a non-empty repo_token so diffs can be fetched."""
    needle = _normalize_repo_url(repo_url)
    matches: list[str] = []
    for uid, reg in user_registrations.items():
        if _normalize_repo_url(reg.repo_url) == needle:
            matches.append(uid)
    if not matches:
        return None
    # Prefer a user that actually has a token
    for uid in matches:
        reg = user_registrations[uid]
        if reg.repo_token or reg.access_token:
            return uid
    return matches[0]  # fallback to first match


def _build_review_mermaid(review) -> str:
    """Build a compact mermaid flowchart for GitHub markdown comments."""
    ast_count = len(getattr(review, "ast_diffs", []) or [])
    refs = len(getattr(review, "reference_traces", []) or [])
    flags = len(getattr(review, "manual_flags", []) or [])
    comments = len(getattr(review, "comments", []) or [])
    verdict = (getattr(review, "overall_assessment", "comment") or "comment").upper()
    return (
        "```mermaid\n"
        "flowchart TD\n"
        "  A[Diff / Commit] --> B[AST Compare]\n"
        f"  B --> C[Files: {ast_count}]\n"
        f"  C --> D[Reference Traces: {refs}]\n"
        f"  D --> E[Manual Flags: {flags}]\n"
        f"  E --> F[AI Comments: {comments}]\n"
        f"  F --> G[Verdict: {verdict}]\n"
        "```\n"
    )


def _review_comment_marker(scope: str, scope_value: str) -> str:
    safe_scope = (scope or "").strip().lower().replace(" ", "_")
    safe_value = (scope_value or "").strip().replace("\n", " ").replace("\r", " ")
    return f"<!-- autocure-review:{safe_scope}:{safe_value} -->"


def _build_github_review_markdown(
    review,
    scope: str,
    scope_value: str,
    report_url: str = "",
    marker: str = "",
) -> str:
    lines = [
        "## AutoCure Code Review",
        f"- Scope: **{scope}** `{scope_value}`",
        f"- Assessment: **{review.overall_assessment}**",
        f"- Score: **{review.overall_score:.1f}**",
        f"- Summary: {review.summary}",
    ]
    if review.ast_insights:
        lines.append(f"- AST insight: {review.ast_insights}")
    lines.append("")
    lines.append("### AST Review Diagram")
    lines.append(_build_review_mermaid(review))
    if review.reference_traces:
        lines.append("### Top Reference Traces")
        for r in review.reference_traces[:8]:
            lines.append(f"- `{r.get('symbol', '?')}`: {r.get('total_references', 0)} references")
    if review.manual_flags:
        lines.append("### Manual Flags")
        for f in review.manual_flags[:8]:
            lines.append(f"- `{f.get('file_path', '?')}` :: `{f.get('symbol', '?')}` — {f.get('reason', '')}")
    if report_url:
        lines.append("")
        lines.append(f"Full report: {report_url}")
    if marker:
        lines.append("")
        lines.append(marker)
    return "\n".join(lines)


@app.post("/api/v1/webhook/github")
async def github_webhook(request: Request, background_tasks: BackgroundTasks):
    """GitHub webhook endpoint for PR and push events."""
    body = await request.body()

    # ── Verify HMAC signature if webhook secret is configured ──
    cfg = get_config()
    webhook_secret = cfg.github.pr_webhook_secret
    if PROFILE == "production":
        allowed, _ = await _rate_check(_client_ip(request), "webhook",
                                       config.rate_limits.webhook_requests_per_minute, 60)
        if not allowed:
            return _rate_limited_response()
        if not isinstance(webhook_secret, str) or not webhook_secret.strip():
            raise HTTPException(status_code=503, detail="Webhook verification is not configured")
        if not validate_webhook_signature(webhook_secret, body,
                                          request.headers.get("X-Hub-Signature-256", "")):
            logger.warning("Webhook rejected: invalid signature")
            raise HTTPException(status_code=401, detail="Invalid signature")
        if request.headers.get("X-GitHub-Event", "") not in {"push", "pull_request", "ping"}:
            raise HTTPException(status_code=400, detail="Unsupported webhook event")
    elif webhook_secret:
        sig_header = request.headers.get("X-Hub-Signature-256", "")
        if not sig_header:
            logger.warning("Webhook rejected: missing X-Hub-Signature-256 header")
            raise HTTPException(status_code=401, detail="Missing signature header")
        expected = "sha256=" + hmac.new(
            webhook_secret.encode(), body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig_header, expected):
            logger.warning("Webhook rejected: invalid signature")
            raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail='Invalid JSON body') from exc
    if not isinstance(payload, dict) or not isinstance(payload.get('repository', {}), dict):
        raise HTTPException(status_code=400, detail='Invalid webhook payload')
    event_type = request.headers.get("X-GitHub-Event", "")
    action = payload.get("action", "")
    repo_name_from_payload = payload.get("repository", {}).get("full_name", "")

    logger.info("Webhook received")

    # ── Handle Push events (commit review) ──
    if event_type == "push":
        repo_url = payload.get("repository", {}).get("html_url", "")
        commits = payload.get("commits", [])
        commit_count = len(commits) if isinstance(commits, list) else 0
        ref = payload.get("ref", "")
        before_sha = payload.get("before", "")
        target_user = None
        if isinstance(repo_url, str):
            target_user = _find_user_by_repo_url(repo_url)
        if not target_user:
            logger.warning("Webhook push: no registered user matched")

        if target_user and commit_count:
            registration = user_registrations.get(target_user)
            if registration is not None:
                try:
                    latest_commit = commits[-1]
                    if not isinstance(latest_commit, dict):
                        raise ValueError("malformed commit")
                    commit_sha = latest_commit.get("id")
                    commit_msg = latest_commit.get("message")
                    if (not isinstance(commit_sha, str) or not commit_sha.strip()
                            or len(commit_sha) > 128):
                        raise ValueError("malformed commit id")
                    if not isinstance(commit_msg, str):
                        raise ValueError("malformed commit message")
                    if (not isinstance(repo_url, str) or not repo_url.strip()
                            or len(repo_url) > 2048):
                        raise ValueError("malformed repo url")
                    if (not isinstance(ref, str) or not ref.strip()
                            or len(ref) > 2048):
                        raise ValueError("malformed ref")
                    raw_author = latest_commit.get("author")
                    if isinstance(raw_author, dict):
                        author_name = raw_author.get("name")
                        author = author_name if isinstance(author_name, str) else ""
                    elif isinstance(raw_author, str):
                        author = raw_author
                    else:
                        author = ""
                    raw_before = before_sha if isinstance(before_sha, str) else ""
                    trigger_payload = {
                        'user_id': target_user,
                        'registration_target': _job_registration_target(registration),
                        'repo_url': repo_url,
                        'ref': ref,
                        'before_sha': raw_before,
                        'commit_sha': commit_sha,
                        'commit_message': commit_msg,
                        'author': author,
                    }
                    normalized = _normalize_job_payload(
                        REVIEW_COMMIT_JOB_KIND, trigger_payload, truncate=True)
                    commit_hash = hashlib.sha256(
                        commit_sha.encode('utf-8')).hexdigest()
                    idempotency_key = (
                        f'review_commit:{target_user}:'
                        f'{normalized["registration_target"]}:{commit_hash}')
                    claim_owner = _new_job_owner()
                    try:
                        job = get_job_store().enqueue_claimed(
                            REVIEW_COMMIT_JOB_KIND, normalized,
                            subject_id=_job_subject_id(
                                REVIEW_COMMIT_JOB_KIND, normalized),
                            scope_key=target_user,
                            idempotency_key=idempotency_key,
                            owner=claim_owner, lease_seconds=JOB_LEASE_SECONDS,
                            max_attempts=JOB_MAX_ATTEMPTS)
                    except Exception as exc:
                        logger.warning("Webhook commit review enqueue failed: %s",
                                       type(exc).__name__)
                        raise HTTPException(status_code=503,
                                            detail="Job queue unavailable") from None
                    _schedule_claimed_job(background_tasks, job, claim_owner)
                    logger.info("Webhook push review queued for %d commit(s)",
                                commit_count)
                except HTTPException:
                    raise
                except Exception as exc:
                    logger.warning("Webhook push review skipped: %s",
                                   type(exc).__name__)

        return {"status": "received", "event": "push", "commits": commit_count,
                "matched_user": target_user or None}

    # ── Handle PR events ──
    if event_type == "pull_request" and action in ("opened", "synchronize", "reopened"):
        pr_data = payload.get("pull_request", {})
        repo_url = payload.get("repository", {}).get("html_url", "")
        target_user = None
        if isinstance(repo_url, str):
            target_user = _find_user_by_repo_url(repo_url)
        if not target_user:
            logger.warning("Webhook PR: no registered user matched")

        if target_user and isinstance(pr_data, dict) and pr_data:
            registration = user_registrations.get(target_user)
            if registration is not None:
                try:
                    head = pr_data.get("head") if isinstance(pr_data.get("head"), dict) else {}
                    base = pr_data.get("base") if isinstance(pr_data.get("base"), dict) else {}
                    user = pr_data.get("user") if isinstance(pr_data.get("user"), dict) else {}
                    raw_pr_number = pr_data.get("number", 0)
                    if (isinstance(raw_pr_number, bool)
                            or not isinstance(raw_pr_number, int)
                            or not 0 <= raw_pr_number <= 2**63 - 1):
                        raise ValueError("malformed pr number")
                    pr_info = PRInfo(
                        pr_id=str(pr_data.get("id", "")),
                        pr_number=raw_pr_number,
                        title=pr_data.get("title", ""),
                        description=pr_data.get("body", "") or "",
                        source_branch=head.get("ref", ""),
                        target_branch=base.get("ref", ""),
                        author=user.get("login", ""),
                        repo_url=repo_url,
                    )
                    head_sha = head.get("sha")
                    idempotency_key = None
                    if (isinstance(head_sha, str) and head_sha
                            and len(head_sha) <= 128):
                        head_hash = hashlib.sha256(
                            head_sha.encode('utf-8')).hexdigest()
                        idempotency_key = (
                            f'review_pr:{target_user}:'
                            f'{_job_registration_target(registration)}:'
                            f'{pr_info.pr_number}:{head_hash}')
                    _queue_pr_review(
                        registration, pr_info, background_tasks,
                        idempotency_key=idempotency_key)
                    logger.info("Webhook PR review queued")
                except HTTPException as exc:
                    if exc.status_code == 503:
                        raise
                    logger.warning("Webhook PR review skipped: %s",
                                   type(exc).__name__)
                except Exception as exc:
                    logger.warning("Webhook PR review skipped: %s",
                                   type(exc).__name__)

    return {"status": "received"}


# ============================================================================
# REST API Endpoints - Health & Status
# ============================================================================

@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "version": "2.0.0",
    }


@app.get("/api/v1/status")
async def system_status(request: Request):
    """Get system status and statistics (production viewers see visible counts)."""
    snapshot = await manager.connection_snapshot()
    if PROFILE == "production" and not _is_admin_caller(_get_user(request)):
        visible = _visible_user_ids(_get_user(request))
        return {
            "status": "running",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "active_connections": sum(1 for uid in snapshot if uid in visible),
            "registered_users": len(visible),
            "repositories_synced": sum(1 for uid in user_repos if uid in visible),
            "ai_provider": config.ai.provider,
        }
    return {
        "status": "running",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "active_connections": len(snapshot),
        "registered_users": len(user_registrations),
        "repositories_synced": len(user_repos),
        "ai_provider": config.ai.provider,
    }


@app.get("/api/v1/openapi.json", tags=["System"])
async def get_openapi_specification():
    """Export the OpenAPI 3.0/3.1 specification for the AutoCure API."""
    return app.openapi()


# ============================================================================
# REST API Endpoints - AST Visualization (replaces Node.js Visualizer/server.js)
# Endpoints match the format expected by the React frontend (AiHealingSystem)
# ============================================================================

@app.post("/upload/zip")
async def upload_zip_project(request: Request, file: UploadFile = File(...)):
    """Upload a ZIP file and get complete project visualization (bounded)."""
    from services.ast_visualizer import get_ast_visualizer
    allowed, _ = await _rate_check(_client_ip(request), "upload",
                                   config.rate_limits.uploads_per_minute, 60)
    if not allowed:
        return _rate_limited_response()
    
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file uploaded")
    
    try:
        buffer = await file.read(config.max_upload_bytes + 1)
        if len(buffer) > config.max_upload_bytes:
            return JSONResponse({"detail": "Request body too large"}, status_code=413)
        visualizer = get_ast_visualizer()
        project_name = file.filename.replace(".zip", "")
        limits = ZipLimits(config.max_zip_entries, config.max_zip_uncompressed_bytes,
                           config.max_zip_file_bytes)
        result = visualizer.parse_zip_project(buffer, project_name, limits=limits)
        
        if "error" in result and result["error"]:
            raise HTTPException(status_code=400, detail=result["error"])
        
        logger.info(f"ZIP parsed: {result['summary']['totalFiles']} files, "
                    f"{result['summary']['totalReferences']} refs, "
                    f"languages: {result['summary']['languages']}")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"ZIP processing error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/upload/file")
async def upload_single_file(request: Request, file: UploadFile = File(...)):
    """Upload a single file for AST visualization (bounded)."""
    from services.ast_visualizer import get_ast_visualizer
    allowed, _ = await _rate_check(_client_ip(request), "upload",
                                   config.rate_limits.uploads_per_minute, 60)
    if not allowed:
        return _rate_limited_response()
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file uploaded")
    try:
        raw = await file.read(config.max_upload_bytes + 1)
        if len(raw) > config.max_upload_bytes:
            return JSONResponse({"detail": "Request body too large"}, status_code=413)
        content = raw.decode("utf-8", errors="replace")
        visualizer = get_ast_visualizer()
        result = visualizer.parse_single_file(file.filename, content)
        
        if result.get("error"):
            logger.warning(f"File parse warning: {result['error']}")
        
        return result
    except Exception as e:
        logger.error(f"File processing error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/parse/code")
async def parse_code_visualizer(body: dict):
    """Parse a code snippet for AST visualization (matches Node.js format)."""
    from services.ast_visualizer import get_ast_visualizer

    raw_code = next((body.get(key) for key in ("code", "content", "source", "snippet", "text")
                     if body.get(key) not in (None, "")), None)
    if raw_code is None:
        logger.warning("/parse/code rejected empty payload")
        raise HTTPException(status_code=400, detail="No code provided")
    if not isinstance(raw_code, str):
        raise HTTPException(status_code=400, detail="Invalid code")
    code = raw_code
    try:
        code_bytes = code.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(status_code=400, detail="Invalid code")
    if len(code_bytes) > min(config.max_code_bytes, config.max_request_bytes):
        raise HTTPException(status_code=400, detail="Code snippet too large")

    filename = body.get("filename") if "filename" in body else body.get("file_name")
    if filename is not None and filename != "":
        if not isinstance(filename, str) or len(filename) > 255:
            raise HTTPException(status_code=400, detail="Invalid filename")
    else:
        filename = ""
    if not filename:
        lang = str(body.get("language", "")).lower().strip()
        lang_ext = {
            "javascript": "js",
            "typescript": "ts",
            "tsx": "tsx",
            "python": "py",
            "json": "json",
            "java": "java",
            "go": "go",
            "rust": "rs",
        }
        filename = f"code.{lang_ext.get(lang, 'js')}"

    raw_error_line = body.get("errorLine", body.get("error_line"))
    try:
        error_line = int(raw_error_line) if raw_error_line is not None else None
    except (TypeError, ValueError):
        error_line = None

    if not code.strip():
        logger.warning("/parse/code rejected empty payload")
        raise HTTPException(status_code=400, detail="No code provided")
    
    try:
        visualizer = get_ast_visualizer()
        result = visualizer.parse_code_snippet(code, filename, error_line)
        
        if "error" in result and result["error"] and "tree" not in result:
            raise HTTPException(status_code=400, detail=result["error"])
        
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"/parse/code failed for filename={filename}: {e}")
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/languages")
async def get_languages_visualizer():
    """Get supported languages with extensions (matches Node.js format)."""
    from services.ast_visualizer import get_languages_info
    return get_languages_info()


# Upload a repo directory for visualization (bonus - for registered repos)
@app.post("/api/v1/visualize/repo")
async def visualize_repo_post(body: dict, request: Request):
    """Parse all files in a user's registered repo for project visualization (cached)."""
    _check_body_service(request, body)
    user_id = body.get("user_id", "")
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id required")

    repo_info = user_repos.get(user_id)
    if not repo_info or not repo_info.local_path:
        raise HTTPException(status_code=404, detail="Repository not found for user")

    # Check Redis cache
    cache_key = f"ast:repo:{user_id}:{repo_info.latest_commit or 'head'}"
    from utils.cache import get_cached, set_cached
    cached = await get_cached(cache_key)
    if cached is not None:
        return cached

    from services.ast_visualizer import get_ast_visualizer
    result = get_ast_visualizer().parse_repo_directory(
        str(repo_info.local_path),
        project_name=user_id,
    )

    if "error" in result and result["error"]:
        raise HTTPException(status_code=400, detail=result["error"])

    await set_cached(cache_key, result, ttl=3600)
    return result


# Keep the original API-prefixed endpoints for backward compatibility
@app.post("/api/v1/parse/code")
async def parse_code_snippet(body: dict):
    """Parse a code snippet and return its AST."""
    code = body.get("code", "")
    language = body.get("language", "javascript")
    if code in (None, ""):
        raise HTTPException(status_code=400, detail="No code provided")
    if not isinstance(code, str):
        raise HTTPException(status_code=400, detail="Invalid code")
    filename = body.get("filename") if "filename" in body else body.get("file_name")
    if filename is not None and filename != "":
        if not isinstance(filename, str) or len(filename) > 255:
            raise HTTPException(status_code=400, detail="Invalid filename")
    if not isinstance(language, str) or len(language) > 64:
        raise HTTPException(status_code=400, detail="Invalid language")
    try:
        code_bytes = code.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(status_code=400, detail="Invalid code")
    if len(code_bytes) > min(config.max_code_bytes, config.max_request_bytes):
        raise HTTPException(status_code=400, detail="Code snippet too large")

    ast_service = get_ast_service()
    root = ast_service.parse_code(code, language)
    if not root:
        raise HTTPException(status_code=422, detail="Failed to parse code")

    from services.ast_service import ASTService
    return {
        "language": language,
        "ast": ASTService.ast_to_dict(root),
    }


@app.post("/api/v1/parse/file")
async def parse_file_endpoint(body: dict, request: Request):
    """Parse a file from a user's repo and return its AST."""
    _check_body_service(request, body)
    user_id = body.get("user_id", "")
    file_path = body.get("file_path", "")
    if not isinstance(user_id, str) or not isinstance(file_path, str):
        raise HTTPException(status_code=400, detail="Invalid file path")
    if not user_id or not file_path:
        raise HTTPException(status_code=400, detail="user_id and file_path required")
    if len(file_path) > 1024:
        raise HTTPException(status_code=400, detail="Invalid file path")

    repo_info = user_repos.get(user_id)
    if not repo_info or not repo_info.local_path:
        raise HTTPException(status_code=404, detail="Repository not found for user")

    if not _is_repo_relative_file(file_path, repo_info.local_path):
        raise HTTPException(status_code=404, detail='Repository file not found')
    full_path = os.path.join(repo_info.local_path, file_path)
    ast_service = get_ast_service()
    root = ast_service.parse_file(full_path)
    if not root:
        raise HTTPException(status_code=422, detail="Failed to parse file")

    from services.ast_service import ASTService
    return {
        "file": file_path,
        "language": ast_service.detect_language(file_path),
        "ast": ASTService.ast_to_dict(root),
    }


@app.get("/api/v1/languages")
async def get_supported_languages():
    """Get list of supported languages for AST parsing."""
    from services.ast_service import EXTENSION_TO_LANGUAGE, LANGUAGE_DISPLAY
    ast_service = get_ast_service()
    return {
        "languages": LANGUAGE_DISPLAY,
        "extensions": EXTENSION_TO_LANGUAGE,
        "tree_sitter_available": bool(ast_service._parsers),
        "loaded_parsers": list(ast_service._parsers.keys()),
    }


@app.get("/api/v1/users")
async def list_dashboard_users(request: Request):
    """List dashboard users. Admins see all; viewers see only themselves."""
    caller = _get_user(request)
    users = _auth.list_users()
    if PROFILE == "production":
        if not _is_admin_caller(caller):
            users = [u for u in users if caller is not None and u.username == caller.username]
    elif caller and caller.role != "admin":
        users = [u for u in users if u.username == caller.username]
    return {
        "users": [
            {"id": u.id, "username": u.username, "role": u.role, "created_at": u.created_at}
            for u in users
        ]
    }


@app.post("/api/v1/users")
async def create_dashboard_user(request: Request):
    """Admin-only viewer provisioning."""
    caller = _get_user(request)
    if caller is None or caller.role != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid username or password policy") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid username or password policy")
    try:
        username, password = validate_account_credentials(body.get("username"), body.get("password"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid username or password policy")
    if _auth.user_exists(username):
        raise HTTPException(status_code=409, detail="User already exists")
    try:
        _auth.create_user(username, password, role="viewer")
    except ValueError:
        raise HTTPException(status_code=409, detail="User already exists")
    user = _auth.get_user_by_username(username)
    if user is None:
        raise HTTPException(status_code=503, detail="User could not be created")
    return JSONResponse(
        {"username": user.username, "role": user.role, "created_at": user.created_at},
        status_code=201,
    )


@app.delete("/api/v1/users/{username}")
async def delete_dashboard_user(username: str, request: Request):
    """Admin-only viewer deletion and session revocation."""
    caller = _get_user(request)
    if caller is None or caller.role != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")
    user = _auth.get_user_by_username(username)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.role == "admin":
        raise HTTPException(status_code=400, detail="Admin accounts cannot be deleted")
    deleted, session_hashes, service_hashes = (
        _auth.delete_user_with_revoked_hashes(user.id))
    if not deleted:
        raise HTTPException(status_code=409, detail="User could not be deleted")
    revoked = list(dict.fromkeys(session_hashes + service_hashes))
    await manager.close_dashboard_for(username)
    await manager.close_service_for(username)
    await manager.close_dashboard_for_token_hashes(revoked)
    await manager.close_service_for_token_hashes(revoked)
    _publish_revoked(revoked)
    return {"status": "deleted", "username": username}


@app.get("/api/v1/connections")
async def get_connections(request: Request):
    """Get connection history for all registered services (scoped by role)."""
    caller = _get_user(request)
    is_admin = _is_admin_caller(caller)

    if PROFILE == "production":
        visible_uids = set(user_registrations.keys()) if is_admin else _visible_user_ids(caller)
    else:
        visible_uids = set(user_registrations.keys())
        if not is_admin:
            caller_username = caller.username if caller else ""
            visible_uids = set()
            for uid, reg in user_registrations.items():
                owner = _registration_owners.get(uid, '')
                if (owner and owner == caller_username) or uid == caller_username:
                    visible_uids.add(uid)

    store = get_report_store()
    live_connections = await manager.connection_snapshot()
    services = []
    for uid in sorted(visible_uids):
        active_conn = live_connections.get(uid)
        latest_report = store.get_latest_for_user(uid)
        total_reports = store.count_for_user(uid)

        is_connected = active_conn is not None
        if is_connected:
            last_connected_at = active_conn.get("connected_at")
        elif latest_report:
            last_connected_at = latest_report.created_at
        else:
            last_connected_at = None

        services.append({
            "user_id": uid,
            "status": "connected" if is_connected else "idle",
            "last_connected_at": last_connected_at,
            "last_event": latest_report.error_type if latest_report else None,
            "confidence": store._norm_conf(latest_report.confidence) if latest_report else None,
            "report_id": latest_report.report_id if latest_report else None,
            "report_url": f"/api/v1/reports/{latest_report.report_id}/view" if latest_report else None,
            "severity": latest_report.severity if latest_report else None,
            "total_reports": total_reports,
        })

    return {
        "services": services,
        "connected": sum(1 for s in services if s["status"] == "connected"),
        "idle": sum(1 for s in services if s["status"] == "idle"),
    }


@app.get("/api/v1/dashboard/summary")
async def dashboard_summary(request: Request):
    """Get a summary of the system state for the dashboard (scoped by role)."""
    caller = _get_user(request)
    is_admin = _is_admin_caller(caller)

    if is_admin:
        visible_uids = set(user_registrations.keys())
    elif PROFILE == "production":
        visible_uids = _visible_user_ids(caller)
    else:
        caller_username = caller.username if caller else ""
        visible_uids = set()
        for uid, reg in user_registrations.items():
            owner = _registration_owners.get(uid, '')
            if (owner and owner == caller_username) or uid == caller_username:
                visible_uids.add(uid)

    snapshot = await manager.connection_snapshot()
    log_uids = set(manager.log_buffers) | set(user_registrations) | set(snapshot)
    if not is_admin:
        log_uids = {uid for uid in log_uids if uid in visible_uids}
    total_logs = 0
    total_errors = 0
    for uid in log_uids:
        logs = await manager.get_service_logs(uid)
        total_logs += len(logs)
        total_errors += sum(
            1 for log in logs
            if log.level.upper() in ("ERROR", "FATAL", "CRITICAL"))
    active_conns = len(snapshot) if is_admin else sum(
        1 for uid in snapshot if uid in visible_uids
    )
    reg_count = len(user_registrations) if is_admin else len(visible_uids)
    repos_synced = len(user_repos) if is_admin else sum(1 for uid in user_repos if uid in visible_uids)

    store = get_report_store()
    if PROFILE == "production" and not is_admin:
        total_reports = sum(store.count_for_user(uid) for uid in visible_uids)
    else:
        total_reports = store.stats().get("total", 0)
    return {
        "registered_services": reg_count,
        "active_connections": active_conns,
        "registered_users": reg_count,
        "repositories_synced": repos_synced,
        "total_logs": total_logs,
        "total_errors": total_errors,
        "total_reports": total_reports,
        "ai_provider": config.ai.provider,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ============================================================================
# REST API Endpoints - Reports
# ============================================================================

def _viewer_report_stats(store, visible_ids) -> dict:
    reports = []
    for uid in sorted(visible_ids):
        reports.extend(store.list_reports(user_id=uid, limit=10**9, offset=0))
    total = len(reports)
    by_type = {}
    by_severity = {}
    for report in reports:
        by_type[report.report_type] = by_type.get(report.report_type, 0) + 1
        by_severity[report.severity] = by_severity.get(report.severity, 0) + 1
    average = min(100.0, 100.0 * sum(float(r.confidence) for r in reports) / total) if total else 0.0
    latest = max((r.created_at for r in reports if r.created_at), default=None)
    return {
        "total": total,
        "total_reports": total,
        "by_type": by_type,
        "by_severity": by_severity,
        "avg_confidence": average,
        "unique_error_types": len({r.error_type for r in reports if r.error_type is not None}),
        "total_proposals": sum((r.proposals_count or 0) for r in reports),
        "latest_report_at": latest,
    }


@app.get("/api/v1/reports")
async def list_reports(
    request: Request,
    user_id: Optional[str] = Query(None),
    report_type: Optional[str] = Query(None),
    error_type: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """List reports with optional filtering (production viewers scoped)."""
    store = get_report_store()
    caller = _get_user(request)
    if PROFILE == "production" and not _is_admin_caller(caller):
        visible = _visible_user_ids(caller)
        if user_id:
            if user_id not in visible:
                raise HTTPException(status_code=404, detail="User not found")
            ids = {user_id}
        else:
            ids = set(visible)
        combined = []
        for uid in sorted(ids):
            combined.extend(store.list_reports(
                user_id=uid, report_type=report_type, error_type=error_type,
                limit=10**9, offset=0,
            ))
        combined.sort(key=lambda r: r.created_at or "", reverse=True)
        total = sum(store.count(user_id=uid, report_type=report_type, error_type=error_type)
                    for uid in ids)
        reports = combined[offset:offset + limit]
    else:
        reports = store.list_reports(
            user_id=user_id,
            report_type=report_type,
            error_type=error_type,
            limit=limit,
            offset=offset,
        )
        total = store.count(user_id=user_id, report_type=report_type, error_type=error_type)
    publishing = {r.report_id: await _report_publishing(r.report_id) for r in reports}
    return {
        "reports": [
            {
                "report_id": r.report_id,
                "user_id": r.user_id,
                "error_type": r.error_type,
                "severity": r.severity,
                "confidence": store._norm_conf(r.confidence),
                "root_cause": r.root_cause,
                "source_file": r.source_file,
                "line_number": r.line_number,
                "report_type": r.report_type,
                "proposals_count": r.proposals_count,
                "created_at": r.created_at,
                "view_url": f"/api/v1/reports/{r.report_id}/view",
                "branch_name": getattr(r, 'branch_name', ''),
                "branch_url": getattr(r, 'branch_url', ''),
                "compare_url": getattr(r, 'compare_url', ''),
                "fix_status": getattr(r, 'fix_status', 'pending'),
                "publishing": publishing.get(r.report_id, False),
            }
            for r in reports
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@app.get("/api/v1/reports/stats")
async def report_stats(request: Request):
    """Get report statistics (production viewers scoped to visible services)."""
    store = get_report_store()
    caller = _get_user(request)
    if PROFILE == "production" and not _is_admin_caller(caller):
        return _viewer_report_stats(store, _visible_user_ids(caller))
    return store.stats()


@app.get("/api/v1/reports/{report_id}")
async def get_report_meta(report_id: str):
    """Get report metadata (JSON)."""
    store = get_report_store()
    rec = store.get(report_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Report not found")
    return {
        "report_id": rec.report_id,
        "user_id": rec.user_id,
        "error_type": rec.error_type,
        "severity": rec.severity,
        "confidence": rec.confidence,
        "root_cause": rec.root_cause,
        "source_file": rec.source_file,
        "line_number": rec.line_number,
        "file_name": rec.file_name,
        "report_type": rec.report_type,
        "fix_status": rec.fix_status,
        "publishing": await _report_publishing(report_id),
        "publication_blocker": _publication_blocker(rec),
        "branch_name": rec.branch_name,
        "compare_url": rec.compare_url,
        "branch_url": rec.branch_url,
        "proposals_count": rec.proposals_count,
        "proposals": _stored_proposals(rec),
        "created_at": rec.created_at,
        "view_url": f"/api/v1/reports/{rec.report_id}/view",
    }


@app.get("/api/v1/reports/{report_id}/proposals")
async def get_report_proposals(report_id: str):
    """Get fix proposals for a specific report (for the Apply Fix UI)."""
    store = get_report_store()
    rec = store.get(report_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Report not found")
    return {"report_id": report_id, "user_id": rec.user_id, "proposals": _stored_proposals(rec)}


@app.get("/api/v1/reports/{report_id}/view")
async def view_report(report_id: str):
    """Serve the full HTML report for browser viewing."""
    store = get_report_store()
    rec = store.get(report_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Report not found")

    file_path = Path(rec.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=410, detail="Report file has been deleted from disk")

    html = file_path.read_text(encoding="utf-8")
    return HTMLResponse(content=html)


@app.delete("/api/v1/reports/{report_id}")
async def delete_report(report_id: str):
    """Delete a report (metadata + file)."""
    conflict = 'Wait for the review branch push to finish before deleting this report.'
    if report_id in _publishing_reports:
        raise HTTPException(status_code=409, detail=conflict)
    if _active_publication_job_or_raise(report_id) is not None:
        raise HTTPException(status_code=409, detail=conflict)
    store = get_report_store()
    rec = store.get(report_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Report not found")
    delete_owner = f"{WORKER_ORIGIN}:delete:{uuid4().hex}"
    lock_redis = await _acquire_publication_lock(
        report_id, conflict_detail=conflict, owner=delete_owner)
    try:
        if report_id in _publishing_reports:
            raise HTTPException(status_code=409, detail=conflict)
        if _active_publication_job_or_raise(report_id) is not None:
            raise HTTPException(status_code=409, detail=conflict)
        if not store.get(report_id):
            raise HTTPException(status_code=404, detail="Report not found")
        try:
            if not store.delete_with_file(report_id):
                raise HTTPException(status_code=409, detail='Could not delete this report. Refresh the list and try again.')
        except OSError as exc:
            raise HTTPException(status_code=503, detail='Report file unavailable. Check file access and try again.') from exc
    finally:
        await _release_publication_lock(lock_redis, report_id, delete_owner)
    return {"status": "deleted", "report_id": report_id}


# ============================================================================
# Static Files (must come after all route definitions)
# ============================================================================

# React Visualizer built assets
_REACT_DIST = Path(__file__).parent.parent / "Visualizer" / "AiHealingSystem" / "dist"
_REACT_ASSETS = _REACT_DIST / "assets"
_STATIC_VIZ_ASSETS = _STATIC_DIR / "visualizer" / "assets"
# Prefer static copy, fallback to original dist
_viz_assets = _STATIC_VIZ_ASSETS if _STATIC_VIZ_ASSETS.exists() else _REACT_ASSETS
if _viz_assets.exists():
    app.mount("/assets", StaticFiles(directory=str(_viz_assets)), name="react_assets")

app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


# ============================================================================
# Entry Point
# ============================================================================

# On Windows a reset connection can strand a Proactor transport in
# Server.wait_closed(). Scope the selector to this Uvicorn server.
SERVER_LOOP = 'asyncio:SelectorEventLoop' if sys.platform == 'win32' else 'auto'


def main():
    """Entry point for the server."""
    try:
        logger.info(r"""
    ╔═══════════════════════════════════════════════════════════════╗
    ║                                                               ║
    ║           ░█▀█░█░█░▀█▀░█▀█░░░░░█▀▀░█░█░█▀▄░█▀▀                ║    
    ║           ░█▀█░█░█░░█░░█░█░▄▄▄░█░░░█░█░█▀▄░█▀▀                ║
    ║           ░▀░▀░▀▀▀░░▀░░▀▀▀░░░░░▀▀▀░▀▀▀░▀░▀░▀▀▀                ║
    ║                                                               ║
    ║           AI-Driven AUTO-CURE Software System                 ║
    ║                                                               ║
    ╚═══════════════════════════════════════════════════════════════╝
        """)
    except (UnicodeEncodeError, UnicodeDecodeError):
        print("\n    === AUTO-CURE  Self-Healing Software System ===\n")
    
    config = get_config()
    
    reload = os.getenv('UVICORN_RELOAD', 'false').strip().lower() in ('1', 'true')
    uvicorn.run(
        'main:app' if reload or config.workers > 1 else app,
        host=config.server.host,
        port=config.server.port,
        loop=SERVER_LOOP,
        workers=config.workers,
        reload=reload,
        reload_dirs=[str(Path(__file__).parent)] if reload else None,
        log_level="info",
        access_log=True,
        use_colors=True,
        ws_max_size=config.max_ws_message_bytes,
    )


if __name__ == "__main__":
    main()
