"""Pure runtime-profile and bootstrap-credential validation helpers."""
from __future__ import annotations

from dataclasses import dataclass
import re
from types import SimpleNamespace
from typing import Mapping, Optional

PROFILES = ("production", "trusted-local")
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,64}$")


class StartupConfigurationError(ValueError):
    """Configuration failed a startup safety guard."""


@dataclass(frozen=True)
class RuntimeSettings:
    profile: str
    host: str
    bind_non_loopback: bool
    trusted_local_container: bool
    bootstrap_admin_username: str
    bootstrap_admin_password: str


def parse_truth(value, name):
    text = str(value).strip()
    if text in ("", "0"):
        return False
    if text == "1":
        return True
    raise StartupConfigurationError(f"{name} must be 0 or 1")


def validate_bootstrap_credentials(username, password) -> tuple[str, str]:
    username = str(username).strip()
    if not USERNAME_RE.fullmatch(username) or not isinstance(password, str):
        raise StartupConfigurationError("Invalid bootstrap credentials")
    if not 12 <= len(password) <= 256 or password.casefold() == username.casefold():
        raise StartupConfigurationError("Invalid bootstrap credentials")
    return username, password


def validate_profile_settings(config) -> RuntimeSettings:
    profile = str(config.profile).strip()
    if profile not in PROFILES:
        raise StartupConfigurationError("AUTOCURE_PROFILE must be production or trusted-local")
    host = str(config.server.host).strip().lower()
    if not host:
        raise StartupConfigurationError("SERVER_HOST must not be empty")
    bind_non_loopback = parse_truth(config.bind_non_loopback, "AUTOCURE_BIND_NON_LOOPBACK")
    trusted_local_container = parse_truth(
        config.trusted_local_container, "AUTOCURE_TRUSTED_LOCAL_CONTAINER"
    )
    if profile == "trusted-local":
        if bind_non_loopback:
            raise StartupConfigurationError("AUTOCURE_BIND_NON_LOOPBACK=1 is not allowed in trusted-local")
        if host not in LOOPBACK_HOSTS and not (trusted_local_container and host == "0.0.0.0"):
            raise StartupConfigurationError("trusted-local requires a loopback listener")
        username = str(getattr(config, "bootstrap_admin_username", "admin")).strip()
        password = getattr(config, "bootstrap_admin_password", "")
        return RuntimeSettings(profile, host, bind_non_loopback, trusted_local_container, username, password)
    if host not in LOOPBACK_HOSTS and not bind_non_loopback:
        raise StartupConfigurationError("production non-loopback listener requires AUTOCURE_BIND_NON_LOOPBACK=1")
    username, password = validate_bootstrap_credentials(
        getattr(config, "bootstrap_admin_username", "admin"),
        getattr(config, "bootstrap_admin_password", ""),
    )
    return RuntimeSettings(profile, host, bind_non_loopback, trusted_local_container, username, password)


def validate_profile_env(env: Mapping[str, str]) -> tuple[Optional[RuntimeSettings], list[str]]:
    config = SimpleNamespace(
        profile=env.get("AUTOCURE_PROFILE", "production"),
        server=SimpleNamespace(host=env.get("SERVER_HOST", "127.0.0.1")),
        bind_non_loopback=env.get("AUTOCURE_BIND_NON_LOOPBACK", ""),
        trusted_local_container=env.get("AUTOCURE_TRUSTED_LOCAL_CONTAINER", ""),
        bootstrap_admin_username=env.get("AUTOCURE_BOOTSTRAP_ADMIN_USERNAME", "admin"),
        bootstrap_admin_password=env.get("AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD", ""),
    )
    try:
        return validate_profile_settings(config), []
    except StartupConfigurationError as exc:
        return None, [str(exc)]
