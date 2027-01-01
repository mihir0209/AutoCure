"""Pure security policy and CSRF/CORS helpers for production profile guards."""

from __future__ import annotations

import hmac
import re
import secrets
from typing import Optional
from urllib.parse import urlsplit


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,64}$")
SERVICE_ID_RE = re.compile(r"^[\w-][\w.-]*$")
_REPORT_PATH_RE = re.compile(r"^/api/v1/reports/([^/]+)(?:/(?:proposals|view))?$")
_DOCS_PATHS = frozenset({
    "/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect", "/api/v1/openapi.json",
})
_VIEWER_POST_PATHS = frozenset({
    "/upload/zip", "/upload/file", "/parse/code",
    "/api/v1/parse/code", "/api/v1/parse/file", "/api/v1/visualize/repo",
})
_PUBLIC_PATHS = frozenset({
    "/health", "/readyz", "/login", "/logout", "/signup",
    "/favicon.ico", "/api/v1/webhook/github",
})


def _invalid_cors() -> ValueError:
    return ValueError("CORS_ORIGINS must list explicit origins")


def _normalize_origin(entry: str, *, production: bool) -> str:
    if not isinstance(entry, str) or not entry:
        raise _invalid_cors()
    if any(char.isspace() for char in entry) or "*" in entry or "@" in entry:
        raise _invalid_cors()
    try:
        parsed = urlsplit(entry)
        port = parsed.port
    except ValueError as exc:
        raise _invalid_cors() from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise _invalid_cors()
    if parsed.username is not None or parsed.password is not None:
        raise _invalid_cors()
    if parsed.path or parsed.query or parsed.fragment or "?" in entry or "#" in entry:
        raise _invalid_cors()
    if "*" in parsed.hostname:
        raise _invalid_cors()
    if port is not None and not 1 <= port <= 65535:
        raise _invalid_cors()
    if production and parsed.scheme == "http" and parsed.hostname.lower() not in LOOPBACK_HOSTS:
        raise _invalid_cors()
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def parse_cors_origins(raw, profile) -> list[str]:
    """Parse CORS_ORIGINS for the given runtime profile."""
    trusted_local = isinstance(profile, str) and profile.strip() == "trusted-local"
    if raw is None:
        return ["*"] if trusted_local else []
    if not isinstance(raw, str):
        raise _invalid_cors()
    entries = [part.strip() for part in raw.split(",")]
    entries = [part for part in entries if part]
    if not entries:
        return ["*"] if trusted_local else []
    if any(part == "*" for part in entries):
        if trusted_local:
            return ["*"]
        raise ValueError("CORS_ORIGINS wildcard is not allowed in production")
    result = []
    seen = set()
    for entry in entries:
        normalized = _normalize_origin(entry, production=not trusted_local)
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def parse_cookie_secure(raw, profile) -> bool:
    """Return whether session cookies use Secure for this profile."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return isinstance(profile, str) and profile.strip() == "production"
    if not isinstance(raw, str):
        raise ValueError("AUTOCURE_COOKIE_SECURE must be 0 or 1")
    value = raw.strip()
    if value == "0":
        return False
    if value == "1":
        return True
    raise ValueError("AUTOCURE_COOKIE_SECURE must be 0 or 1")


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_matches(cookie_value, supplied_value) -> bool:
    if not isinstance(cookie_value, str) or not isinstance(supplied_value, str):
        return False
    if not cookie_value or not supplied_value:
        return False
    try:
        return hmac.compare_digest(cookie_value.encode("utf-8"), supplied_value.encode("utf-8"))
    except (TypeError, UnicodeError):
        return False


def is_docs_path(path: str) -> bool:
    return path in _DOCS_PATHS


def is_public_path(path: str) -> bool:
    return path in _PUBLIC_PATHS or path.startswith("/static/")


def is_api_path(path: str) -> bool:
    return path.startswith(("/api/", "/upload/", "/parse/")) or path == "/languages"


def is_admin_only(method: str, path: str) -> bool:
    method = (method or "").upper()
    if method in ("GET", "HEAD") and path == "/api/v1/logs/server":
        return True
    if method in SAFE_METHODS:
        return False
    if method == "POST" and path in _VIEWER_POST_PATHS:
        return False
    if method == "POST" and re.fullmatch(r"/api/v1/repo/[^/]+/ast", path):
        return False
    return True


def service_id_from_path(path: str) -> Optional[str]:
    match = (re.fullmatch(r"/api/v1/user/([^/]+)", path)
             or re.fullmatch(r"/api/v1/repo/([^/]+)(?:/.*)?", path)
             or re.fullmatch(r"/api/v1/logs/([^/]+)", path)
             or re.fullmatch(r"/api/v1/fix/apply/([^/]+)", path)
             or re.fullmatch(r"/api/v1/review/([^/]+)/.*", path))
    return match.group(1) if match else None


def report_id_from_path(path: str) -> Optional[str]:
    match = _REPORT_PATH_RE.fullmatch(path)
    if not match or match.group(1) == "stats":
        return None
    return match.group(1)


def validate_account_credentials(username, password) -> tuple[str, str]:
    if not isinstance(username, str) or not isinstance(password, str):
        raise ValueError("Invalid username or password policy")
    normalized = username.strip()
    if (not USERNAME_RE.fullmatch(normalized) or normalized.casefold() == "admin"
            or not 12 <= len(password) <= 256
            or password.casefold() == normalized.casefold()):
        raise ValueError("Invalid username or password policy")
    return normalized, password


def valid_service_id(value) -> bool:
    return isinstance(value, str) and bool(SERVICE_ID_RE.fullmatch(value))


def valid_websocket_origin(origin, host) -> bool:
    if origin is None or origin == "":
        return True
    if not isinstance(origin, str) or not isinstance(host, str) or not host:
        return False
    if any(char.isspace() for char in origin) or any(char.isspace() for char in host):
        return False
    if "@" in host or host.startswith("/") or "?" in host or "#" in host:
        return False
    try:
        origin_parts = urlsplit(origin)
        origin_port = origin_parts.port
    except ValueError:
        return False
    if origin_parts.scheme not in ("http", "https") or not origin_parts.hostname:
        return False
    if origin_parts.username is not None or origin_parts.password is not None:
        return False
    if origin_parts.path or origin_parts.query or origin_parts.fragment:
        return False
    if "*" in origin_parts.hostname or "@" in origin:
        return False
    try:
        host_parts = urlsplit("//" + host)
        host_port = host_parts.port
    except ValueError:
        return False
    if not host_parts.hostname or host_parts.username is not None or host_parts.password is not None:
        return False
    if host_parts.path or host_parts.query or host_parts.fragment:
        return False
    default_port = 443 if origin_parts.scheme == "https" else 80
    if origin_port is not None and not 1 <= origin_port <= 65535:
        return False
    if host_port is not None and not 1 <= host_port <= 65535:
        return False
    if origin_parts.hostname.lower() != host_parts.hostname.lower():
        return False
    return (origin_port if origin_port is not None else default_port) == (
        host_port if host_port is not None else default_port
    )


def csrf_fetch_script() -> str:
    """Return a same-origin fetch wrapper injecting X-CSRF-Token when present."""
    return """<script>
(function(){
  var _origFetch = window.fetch;
  function _csrfCookie() {
    var parts = document.cookie ? document.cookie.split('; ') : [];
    for (var i = 0; i < parts.length; i++) {
      var pair = parts[i].split('=');
      if (pair[0] === 'csrf_token') return decodeURIComponent(pair.slice(1).join('='));
    }
    return '';
  }
  window.fetch = function(input, init) {
    var opts = init ? Object.assign({}, init) : {};
    var resolved;
    try {
      var rawUrl;
      if (typeof input === 'string') rawUrl = input;
      else if (input && typeof input.url === 'string') rawUrl = input.url;
      else if (input && typeof input.href === 'string') rawUrl = input.href;
      else rawUrl = String(input);
      resolved = new URL(rawUrl, location.href);
    } catch (e) {
      resolved = null;
    }
    var method = ((opts.method || (input && input.method) || 'GET') + '').toUpperCase();
    if (resolved && resolved.origin === location.origin &&
        ['GET', 'HEAD', 'OPTIONS'].indexOf(method) === -1) {
      var token = _csrfCookie();
      if (token) {
        var headers = new Headers(opts.headers || (input && input.headers) || {});
        if (!headers.has('X-CSRF-Token')) headers.set('X-CSRF-Token', token);
        opts.headers = headers;
      }
    }
    return _origFetch.call(this, input, opts);
  };
})();
</script>"""
