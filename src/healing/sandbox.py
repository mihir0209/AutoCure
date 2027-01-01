"""Opt-in execution sandbox policy helpers for healing verification."""

from __future__ import annotations

import platform
import shutil
from dataclasses import dataclass
from typing import List, Optional, Sequence


class SandboxUnavailable(RuntimeError):
    """Raised when a requested sandbox capability is unavailable on this host."""


@dataclass(frozen=True)
class SandboxPolicy:
    isolate_network: bool = False
    max_output_bytes: int = 1_000_000
    timeout_seconds: float = 120.0


def platform_name() -> str:
    return platform.system().lower()


def wrap_command(command: Sequence[str], *, isolate_network: bool = False,
                 system: Optional[str] = None) -> List[str]:
    """Return a command wrapped with available OS isolation controls.

    Linux network namespace isolation requires ``unshare`` and the host's
    capabilities; it is intentionally opt-in because many CI containers deny
    ``unshare -n``. Windows/macOS raise SandboxUnavailable when requested so
    callers never silently believe network isolation is active.
    """
    argv = [str(part) for part in command]
    if not isolate_network:
        return argv
    system = (system or platform_name()).lower()
    if system != "linux":
        raise SandboxUnavailable("Network namespace isolation is Linux-only")
    unshare = shutil.which("unshare")
    if not unshare:
        raise SandboxUnavailable("unshare binary is not available")
    return [unshare, "-n", "--", *argv]
