"""Distributed event bridge and publication-lock helpers (H5)."""

from __future__ import annotations

import json
import logging
import uuid

logger = logging.getLogger("distributed")

EVENTS_CHANNEL = "autocure:events"
PUBLISH_LOCK_PREFIX = "autocure:publish:"
_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
_RENEW_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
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
