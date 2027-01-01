"""Best-effort secret redaction for incident data and untrusted AI evidence."""

from __future__ import annotations

import ast
import json
import math
import re
from typing import Any

REDACTED = "[REDACTED]"

_SECRET_KEY_RE = re.compile(
    r"(?i)(?:authorization|password|passwd|secret|token|api[_-]?key|"
    r"access[_-]?key|private[_-]?key|client[_-]?secret)"
)
_JSON_SECRET_KEY = (
    r"[A-Za-z0-9_-]*(?:authorization|password|passwd|secret|token|"
    r"api[_-]?key|access[_-]?key|private[_-]?key)[A-Za-z0-9_-]*"
)
_FREE_SECRET_KEY = (
    r"(?:[A-Za-z0-9]+[_-])*(?:proxy-authorization|authorization|"
    r"api[_-]?key|access[_-]?token|access[_-]?key(?:_id)?|"
    r"refresh[_-]?token|session[_-]?token|private[_-]?key|"
    r"client[_-]?secret|secret|password|passwd|token)"
)
_MAX_REDACTION_DEPTH = 64


def _redact_quoted_json_field(match: re.Match[str]) -> str:
    quote, key = match.group(1), match.group(2)
    return f"{quote}{key}{quote}:{quote}{REDACTED}{quote}"


_PATTERNS = (
    (re.compile(
        rf"(?i)([\"'])({_JSON_SECRET_KEY})\1\s*:\s*(?:\"(?:\\.|[^\"\\])*\"|"
        r"'(?:\\.|[^'\\])*'|[^\s{}\[\],\"']+)"),
     _redact_quoted_json_field),
    (re.compile(
        r"(?i)\b(proxy-authorization|authorization)\s*[:=]\s*"
        r"(?:\"[^\"]*\"|'[^']*'|(?:bearer|basic)?\s*[^\s,;\"']+)"),
     r"\1: " + REDACTED),
    (re.compile(
        r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
     r"\1 " + REDACTED),
    (re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|"
        r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
        r"AKIA[0-9A-Z]{16})\b"),
     REDACTED),
    (re.compile(
        rf"(?i)\b({_FREE_SECRET_KEY})\s*[:=]\s*"
        r"(?:\"[^\"]*\"|'[^']*'|[^\s\"'&,;]+)"),
     r"\1=" + REDACTED),
    (re.compile(
        r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
     REDACTED),
)


def _bracket_pairs(text: str) -> dict:
    """Map balanced {}/[] opener indexes to their exclusive end index in O(n)."""
    pairs = {}
    stack = []
    quote = None
    escaped = False
    for index, char in enumerate(text):
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if stack and char in ("'", '"'):
            quote = char
        elif char == "{":
            stack.append(("}", index))
        elif char == "[":
            stack.append(("]", index))
        elif char in "}]":
            if stack and stack[-1][0] == char:
                _, start = stack.pop()
                pairs[start] = index + 1
    return pairs


def _redact_embedded_json(text: str) -> str:
    """Mask secret-keyed fields inside JSON/Python-repr literals in free text."""
    decoder = json.JSONDecoder()
    pairs = _bracket_pairs(text)
    result = []
    index = 0
    length = len(text)
    changed = False
    while index < length:
        char = text[index]
        end = pairs.get(index) if char in "{[" else None
        if end is not None:
            candidate = text[index:end]
            value = None
            style = None
            try:
                parsed, parsed_end = decoder.raw_decode(candidate)
            except (ValueError, RecursionError, MemoryError):
                parsed, parsed_end = None, 0
            if (isinstance(parsed, (dict, list))
                    and parsed_end == len(candidate)):
                value, style = parsed, "json"
            else:
                try:
                    parsed = ast.literal_eval(candidate)
                except (ValueError, SyntaxError, TypeError,
                        MemoryError, RecursionError):
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    value, style = parsed, "repr"
            if value is None:
                # Skip past malformed/unparseable structured chunks instead of
                # retrying every nested opener.
                result.append(candidate)
                index = end
                continue
            try:
                sanitized = redact_value(value)
            except (RecursionError, MemoryError):
                sanitized = value
            if sanitized != value:
                try:
                    if style == "json":
                        replacement = json.dumps(
                            sanitized, ensure_ascii=False,
                            separators=(",", ":"), allow_nan=False)
                    else:
                        replacement = repr(sanitized)
                except (ValueError, TypeError, RecursionError, MemoryError):
                    replacement = None
                if replacement is not None:
                    result.append(replacement)
                    index = end
                    changed = True
                    continue
            result.append(candidate)
            index = end
            continue
        result.append(char)
        index += 1
    return "".join(result) if changed else text


def redact_secrets(text: Any) -> Any:
    if not isinstance(text, str) or not text:
        return text
    redacted = _redact_embedded_json(text)
    for pattern, replacement in _PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_value(value: Any, *, _depth: int = 0) -> Any:
    """Redact strings recursively in JSON-like values; secret-keyed fields are masked."""
    if _depth > _MAX_REDACTION_DEPTH:
        return REDACTED if value is not None else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if (isinstance(key, str) and _SECRET_KEY_RE.search(key)
                    and item is not None):
                result[key] = REDACTED
                continue
            result[key] = redact_value(item, _depth=_depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_value(item, _depth=_depth + 1) for item in value]
    return value
