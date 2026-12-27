"""Pure request/upload/ZIP/log bounds, webhook signatures and local rate limiting."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import hmac
import json
import posixpath
import re
import threading
import time
from typing import Optional


SIGNATURE_RE = re.compile(r"^sha256=([0-9a-fA-F]{64})$")


class RequestLimitError(ValueError):
    """Generic request limit failure without payload details."""


def parse_limit(raw, name, default, *, minimum=1, maximum) -> int:
    if raw is None or raw == "":
        return default
    text = str(raw).strip()
    if not re.fullmatch(r"[0-9]+", text):
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    value = int(text)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def truncate_text(value, max_bytes: int) -> str:
    if not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return raw.decode("utf-8", errors="ignore")
    return raw[:max_bytes].decode("utf-8", errors="ignore")


@dataclass(frozen=True)
class ZipLimits:
    max_entries: int = 1000
    max_uncompressed_bytes: int = 50 * 1024 * 1024
    max_file_bytes: int = 5 * 1024 * 1024
    max_ratio: int = 100


def _validate_zip_name(name: str, *, is_dir: bool) -> str:
    if not isinstance(name, str) or not name:
        raise RequestLimitError("Invalid archive entry")
    if "\x00" in name or "\\" in name:
        raise RequestLimitError("Invalid archive entry")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise RequestLimitError("Invalid archive entry")
    trailing = name.endswith("/")
    if trailing and not is_dir:
        raise RequestLimitError("Invalid archive entry")
    stripped = name[:-1] if trailing else name
    if not stripped:
        raise RequestLimitError("Invalid archive entry")
    parts = stripped.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise RequestLimitError("Invalid archive entry")
    normalized = posixpath.normpath(stripped)
    if normalized != stripped:
        raise RequestLimitError("Invalid archive entry")
    return normalized.casefold()


def validate_zip_entries(zf, limits: ZipLimits):
    infos = zf.infolist()
    if len(infos) > limits.max_entries:
        raise RequestLimitError("Archive exceeds configured limits")
    files = []
    seen = set()
    total = 0
    for info in infos:
        is_dir = bool(info.is_dir() or info.filename.endswith("/") or info.orig_filename.endswith("/"))
        raw_name = getattr(info, "orig_filename", info.filename)
        key_raw = _validate_zip_name(raw_name, is_dir=is_dir)
        key_effective = _validate_zip_name(info.filename, is_dir=is_dir)
        if key_raw != key_effective:
            raise RequestLimitError("Invalid archive entry")
        if key_effective in seen:
            raise RequestLimitError("Invalid archive entry")
        seen.add(key_effective)
        if info.flag_bits & 0x1:
            raise RequestLimitError("Invalid archive entry")
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise RequestLimitError("Invalid archive entry")
        if is_dir:
            continue
        if info.file_size > limits.max_file_bytes or info.compress_size < 0:
            raise RequestLimitError("Archive exceeds configured limits")
        if info.file_size > max(1024, info.compress_size * limits.max_ratio):
            raise RequestLimitError("Archive exceeds configured limits")
        total += info.file_size
        if total > limits.max_uncompressed_bytes:
            raise RequestLimitError("Archive exceeds configured limits")
        files.append(info)
    if not files:
        raise RequestLimitError("Invalid archive entry")
    return files


class BodyLimitMiddleware:
    def __init__(self, app, *, max_request_bytes: int, max_upload_bytes: int,
                 upload_paths=("/upload/zip", "/upload/file")):
        self.app = app
        self.max_request_bytes = int(max_request_bytes)
        self.max_upload_bytes = int(max_upload_bytes)
        self.upload_paths = frozenset(upload_paths)
        self._response_body = json.dumps({"detail": "Request body too large"}).encode("utf-8")
        self._response_headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(self._response_body)).encode("ascii")),
        ]

    async def _send_413(self, send):
        await send({"type": "http.response.start", "status": 413, "headers": self._response_headers})
        await send({"type": "http.response.body", "body": self._response_body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        limit = (self.max_upload_bytes if scope.get("path") in self.upload_paths
                 else self.max_request_bytes)
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    declared = int(value.decode("ascii").strip())
                except (ValueError, UnicodeDecodeError):
                    break
                if declared > limit:
                    await self._send_413(send)
                    return
                break
        count = 0
        exceeded = False
        replaced = False
        response_started = False

        async def limited_receive():
            nonlocal count, exceeded
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body") or b""
                count += len(body)
                if count > limit:
                    exceeded = True
                    raise RequestLimitError("Request body too large")
            return message

        async def send_wrapper(message):
            nonlocal replaced, response_started
            if exceeded:
                if not response_started and not replaced:
                    replaced = True
                    await self._send_413(send)
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, send_wrapper)
        except RequestLimitError:
            if not response_started and not replaced:
                replaced = True
                await self._send_413(send)


def validate_webhook_signature(secret, payload: bytes, signature) -> bool:
    if not isinstance(secret, str) or not secret.strip():
        return False
    if not isinstance(payload, (bytes, bytearray)):
        return False
    if not isinstance(signature, str):
        return False
    match = SIGNATURE_RE.fullmatch(signature)
    if not match:
        return False
    try:
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), bytes(payload), hashlib.sha256).hexdigest()
    except (UnicodeError, TypeError):
        return False
    return hmac.compare_digest(signature.lower(), expected)


class LocalRateLimiter:
    def __init__(self, max_keys: int = 10000):
        self.max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], deque] = {}

    def check(self, key: str, limit_type: str, max_requests: int,
              window_seconds: int) -> tuple[bool, int]:
        if not isinstance(max_requests, int) or max_requests <= 0 or window_seconds <= 0:
            return False, 0
        now = time.monotonic()
        cutoff = now - window_seconds
        bucket_key = (str(limit_type), str(key))
        with self._lock:
            for existing in list(self._buckets):
                deque_ref, existing_window = self._buckets[existing]
                existing_cutoff = now - existing_window
                while deque_ref and deque_ref[0] <= existing_cutoff:
                    deque_ref.popleft()
                if not deque_ref:
                    del self._buckets[existing]
            existing = self._buckets.get(bucket_key)
            if existing is None:
                if len(self._buckets) >= self.max_keys:
                    oldest = next(iter(self._buckets))
                    del self._buckets[oldest]
                bucket = deque()
                self._buckets[bucket_key] = (bucket, window_seconds)
            else:
                bucket, _stored_window = existing
            count = len(bucket)
            if count >= max_requests:
                return False, count
            bucket.append(now)
            return True, count + 1

    def reset(self):
        with self._lock:
            self._buckets.clear()


_local_limiter = LocalRateLimiter()


def local_rate_limiter() -> LocalRateLimiter:
    return _local_limiter


def reset_local_rate_limiter():
    _local_limiter.reset()
