"""Distributed event bridge and publication-lock helpers (H5)."""

from __future__ import annotations

import json
import logging
import uuid

logger = logging.getLogger("distributed")

EVENTS_CHANNEL = "autocure:events"
PUBLISH_LOCK_PREFIX = "autocure:publish:"
LIVE_CONNECTION_KEY_PREFIX = "autocure:live:connection:"
LIVE_CONNECTION_TTL_SECONDS = 60
LIVE_CONNECTION_HEARTBEAT_SECONDS = 20
_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
_RENEW_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)
_CLAIM_LIVE_LUA = (
    "local prev = redis.call('get', KEYS[1]) "
    "local pttl = redis.call('pttl', KEYS[1]) "
    "redis.call('set', KEYS[1], ARGV[1], 'EX', ARGV[2]) "
    "if prev == false then return {false, pttl} end "
    "return {prev, pttl}"
)
_RESTORE_LIVE_LUA = (
    "if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end "
    "local prev = ARGV[2] "
    "local pttl = tonumber(ARGV[3]) "
    "if prev ~= '' and pttl and pttl > 0 then "
    "redis.call('psetex', KEYS[1], pttl, prev) "
    "else redis.call('del', KEYS[1]) end "
    "return 1"
)


def worker_origin() -> str:
    return uuid.uuid4().hex


def envelope(origin: str, kind: str, payload: dict) -> dict:
    return {"origin": origin, "kind": kind, "payload": payload}


async def publish_event(redis, origin: str, kind: str, payload: dict) -> bool:
    if redis is None:
        return False
    try:
        await redis.publish(EVENTS_CHANNEL, json.dumps(envelope(origin, kind, payload), default=str))
        return True
    except Exception as exc:
        logger.warning("Event publish failed: %s", type(exc).__name__)
        return False


async def acquire_lock(redis, key: str, owner: str, ttl: int = 300) -> bool:
    if redis is None:
        return False
    return bool(await redis.set(key, owner, nx=True, ex=int(ttl)))


async def renew_lock(redis, key: str, owner: str, ttl: int = 300) -> bool:
    if redis is None:
        return False
    try:
        return bool(await redis.eval(_RENEW_LUA, 1, key, owner, int(ttl)))
    except Exception:
        return False


async def release_lock(redis, key: str, owner: str) -> bool:
    if redis is None:
        return False
    try:
        return bool(await redis.eval(_RELEASE_LUA, 1, key, owner))
    except Exception:
        return False


async def lock_exists(redis, key: str) -> bool:
    if redis is None:
        return False
    try:
        return bool(await redis.exists(key))
    except Exception:
        return False


def live_connection_key(service_id: str) -> str:
    return f"{LIVE_CONNECTION_KEY_PREFIX}{service_id}"


def _decode_redis_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


async def claim_live_connection(redis, service_id: str, value: str,
                                ttl: int = LIVE_CONNECTION_TTL_SECONDS):
    """Atomically claim a live service connection; return (prev_value, prev_pttl_ms)."""
    if redis is None:
        raise RuntimeError("Redis unavailable")
    ttl = int(ttl)
    if ttl <= 0:
        raise ValueError("ttl must be positive")
    result = await redis.eval(
        _CLAIM_LIVE_LUA, 1, live_connection_key(service_id), value, ttl)
    if isinstance(result, (list, tuple)) and len(result) >= 2:
        previous = _decode_redis_text(result[0])
        if previous in (None, False, ""):
            previous = None
        try:
            pttl = int(result[1]) if result[1] is not None else None
        except (TypeError, ValueError):
            pttl = None
        return previous, pttl
    previous = _decode_redis_text(result)
    if previous in (None, False, ""):
        previous = None
    return previous, None


async def restore_live_connection(redis, service_id: str, claimed_value: str,
                                  previous_value, previous_pttl_ms) -> bool:
    """Restore a previous live claim if our claimed value is still current."""
    if redis is None:
        raise RuntimeError("Redis unavailable")
    valid_prior = (
        isinstance(previous_value, str) and bool(previous_value)
        and type(previous_pttl_ms) is int and previous_pttl_ms > 0
    )
    if not valid_prior:
        stored_previous = ""
        ttl_ms = -1
    else:
        stored_previous = previous_value
        ttl_ms = previous_pttl_ms
    result = await redis.eval(
        _RESTORE_LIVE_LUA, 1, live_connection_key(service_id),
        claimed_value, stored_previous, ttl_ms)
    return bool(result)


async def renew_live_connection(redis, service_id: str, value: str,
                                ttl: int = LIVE_CONNECTION_TTL_SECONDS) -> bool:
    if redis is None:
        raise RuntimeError("Redis unavailable")
    result = await redis.eval(
        _RENEW_LUA, 1, live_connection_key(service_id), value, int(ttl))
    return bool(result)


async def release_live_connection(redis, service_id: str, value: str) -> bool:
    if redis is None:
        raise RuntimeError("Redis unavailable")
    result = await redis.eval(
        _RELEASE_LUA, 1, live_connection_key(service_id), value)
    return bool(result)
