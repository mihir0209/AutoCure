"""Deterministic opt-in experimental sanitizer registry.

These modules are intentionally not part of the supported ``heal`` pipeline:
the supported contract remains the compile-checked ASTPatcher + verifier.
They can be imported explicitly by name for experiments or future adapters.
"""

from __future__ import annotations

import importlib
from pathlib import Path

_EXPERIMENTAL_MODULES = (
    "async_deadlock_sanitizer",
    "command_injection_sanitizer",
    "crypto_sanitizer",
    "deserialization_rce_healer",
    "deserialization_sanitizer",
    "dict_pollution_sanitizer",
    "exception_boundary_synthesizer",
    "executor_session_sanitizer",
    "format_string_healer",
    "import_cycle_synthesizer",
    "insecure_random_sanitizer",
    "invariant_guard_synthesizer",
    "jwt_confusion_sanitizer",
    "ldap_injection_healer",
    "nosql_injection_sanitizer",
    "null_safety_synthesizer",
    "open_redirect_healer",
    "path_traversal_healer",
    "path_traversal_sanitizer",
    "redos_synthesizer",
    "reentrancy_dos_healer",
    "resource_leak_synthesizer",
    "secrets_sanitizer",
    "shell_injection_healer",
    "sql_injection_synthesizer",
    "ssrf_jail_healer",
    "ssrf_sanitizer",
    "stream_memory_sanitizer",
    "tempfile_symlink_healer",
    "tempfile_toctou_sanitizer",
    "timing_attack_sanitizer",
    "xxe_sanitizer",
)


def list_sanitizers() -> list[dict]:
    root = Path(__file__).resolve().parent
    items = []
    for name in _EXPERIMENTAL_MODULES:
        path = root / f"{name}.py"
        doc = ""
        if path.is_file():
            try:
                first = path.read_text(encoding="utf-8", errors="ignore").splitlines()
                doc = next((line.strip() for line in first if line.strip() and not line.startswith('"""')), "")
            except OSError:
                doc = ""
        items.append({
            "name": name,
            "module": f"healing.{name}",
            "available": path.is_file(),
            "summary": doc[:160],
        })
    return items


def load_sanitizer(name: str):
    if name not in _EXPERIMENTAL_MODULES:
        raise ValueError(f"Unknown experimental sanitizer: {name}")
    return importlib.import_module(f"healing.{name}")
