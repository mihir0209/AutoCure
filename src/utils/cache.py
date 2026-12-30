"""
Safe async cache wrapper around RedisService.
Every method returns None/False on failure so callers never handle Redis errors.
"""

import json
import logging
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)


def _redis():
    from database.redis_service import redis_service
    return redis_service


def _available() -> bool:
    rs = _redis()
    return rs is not None and rs.redis is not None and rs._initialized


async def get_cached(key: str) -> Optional[Any]:
    """Get a cached value. Returns None on miss or Redis failure."""
    if not _available():
        return None
    try:
        raw = await _redis().redis.get(key)
        if raw is None:
            return None
        return json.loads(raw)
    except Exception as e:
        logger.debug("Cache GET %s failed: %s", key, e)
        return None


async def set_cached(key: str, data: Any, ttl: int = 3600) -> bool:
    """Set a cached value with TTL in seconds. Returns False on failure."""
    if not _available():
        return False
    try:
        await _redis().redis.setex(key, ttl, json.dumps(data, default=str))
        return True
    except Exception as e:
        logger.debug("Cache SET %s failed: %s", key, e)
        return False


async def delete_cached(*keys: str) -> bool:
    """Delete one or more cache keys. Returns False on failure."""
    if not _available() or not keys:
        return False
    try:
        await _redis().redis.delete(*keys)
        return True
    except Exception as e:
        logger.debug("Cache DEL %s failed: %s", keys, e)
        return False


async def check_rate(user_id: str, limit_type: str, max_req: int, window: int = 60) -> Tuple[bool, int]:
    """Enforce rate limits using Redis when healthy, else the local fail-closed limiter."""
    from request_limits import local_rate_limiter
    try:
        if _available():
            try:
                return await _redis().check_rate_limit(user_id, limit_type, max_req, window)
            except Exception as exc:
                logger.warning("Rate limit Redis failure; using local limiter: %s", type(exc).__name__)
        return local_rate_limiter().check(user_id, limit_type, max_req, window)
    except Exception as exc:
        logger.warning("Rate limit limiter failure; denying: %s", type(exc).__name__)
        return False, 0


def reset_local_rate_limiter():
    from request_limits import reset_local_rate_limiter as reset
    reset()


async def buffer_log(user_id: str, log_entry: dict) -> int:
    """Buffer a log entry to Redis. Returns 0 on failure."""
    if not _available():
        return 0
    try:
        return await _redis().buffer_log(user_id, "", log_entry)
    except Exception as e:
        logger.debug("Log buffer failed: %s", e)
        return 0


async def clear_log_buffer(user_id: str) -> None:
    """Clear Redis log buffer for a user."""
    if not _available():
        return
    try:
        await _redis().clear_log_buffer(user_id, "")
    except Exception:
        pass


async def append_service_log(user_id: str, log_entry: dict) -> bool:
    """Append a full bounded log entry to the durable Redis list."""
    if not _available():
        return False
    try:
        await _redis().append_service_log(user_id, log_entry)
        return True
    except Exception as exc:
        logger.debug("Service log append failed: %s", type(exc).__name__)
        return False


async def get_service_logs(user_id: str, limit: Optional[int] = None):
    """Return durable logs (list), or None when Redis is unavailable/errors."""
    if not _available():
        return None
    try:
        return await _redis().get_service_logs(user_id, limit=limit)
    except Exception as exc:
        logger.debug("Service log read failed: %s", type(exc).__name__)
        return None


async def clear_service_logs(user_id: str) -> bool:
    """Clear durable logs; True when Redis delete succeeded (including 0 keys)."""
    if not _available():
        return False
    try:
        await _redis().clear_service_logs(user_id)
        return True
    except Exception as exc:
        logger.debug("Service log clear failed: %s", type(exc).__name__)
        return False
