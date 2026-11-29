# Copyright 2026 tangniutt and contributors
# SPDX-License-Identifier: Apache-2.0
#
# Portions adapted from worker-bridge (src/worker_bridge/redaction.py)
#   https://github.com/trollbot2012/worker-bridge
#   Copyright (c) 2026 worker-bridge contributors
#   Licensed under the MIT License (see NOTICE).
"""Secret redaction applied to every output and every log AgentKit writes."""

from __future__ import annotations

import re
from typing import Any, BinaryIO

MASK = "[REDACTED]"
PRIVATE_KEY_MASK = "[REDACTED PRIVATE KEY]"
_PRIVATE_KEY_BEGIN = r"-----BEGIN [A-Z0-9 ]*?PRIVATE KEY-----"
_PRIVATE_KEY_END = r"-----END [A-Z0-9 ]*?PRIVATE KEY-----"
_PEM_BLOCK = re.compile(_PRIVATE_KEY_BEGIN + r".*?" + _PRIVATE_KEY_END, re.DOTALL)
_PEM_BEGIN = re.compile(_PRIVATE_KEY_BEGIN)
_PEM_END = re.compile(_PRIVATE_KEY_END)
REDACT_CHUNK_BYTES = 1 << 20

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization headers, optionally bearer-prefixed.
    (re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)[^\s,;'\"]+"), r"\1" + MASK),
    # PEM private-key blocks (multi-line).
    (_PEM_BLOCK, PRIVATE_KEY_MASK),
    # Credentials embedded in a URL: scheme://user:PASSWORD@host
    (re.compile(r"(?i)(?<![a-z0-9+.\-])([a-z][a-z0-9+.\-]{0,30}://[^:@/\s]{1,256}:)[^@/\s]{1,256}(@)"), r"\1" + MASK + r"\2"),
    # Provider token prefixes (OpenAI/Anthropic sk-, GitHub, Slack, Stripe, HF, Groq, xAI ...).
    (
        re.compile(
            r"\b(?:sk|rk|pk_live|sk_live|ghp|gho|ghu|ghs|ghr|github_pat|glpat|xox[baprs]|hf|gsk|xai|ms)"
            r"[-_][A-Za-z0-9_\-]{16,}"
        ),
        MASK,
    ),
    # AWS access-key identifiers.
    (re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA)[0-9A-Z]{16}\b"), MASK),
    # Google API keys.
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), MASK),
    # key/token/password/secret assignments with a literal-looking value (>=12 chars).
    # Narrower than worker-bridge on purpose so ordinary code (`token = get()`) is not mangled.
    (
        re.compile(
            r"(?i)((?:api[_-]?key|access[_-]?token|auth[_-]?token|secret[_-]?key|client[_-]?secret|password|passwd)"
            r"[\"']?\s*[:=]\s*[\"']?)([A-Za-z0-9_\-/+=.]{12,})"
        ),
        r"\1" + MASK,
    ),
)


_EXTRA: set = set()
_REDACT_HINTS = (
    "authorization", "-----begin ", "://", "key", "token", "secret", "password", "passwd", "aiza",
    "sk", "rk", "pk_live", "ghp", "gho", "ghu", "ghs", "ghr", "github_pat", "glpat", "xox",
    "hf", "gsk", "xai", "ms",
    *(p.lower() for p in ("AKIA", "ASIA", "AGPA", "AIDA", "AROA", "AIPA", "ANPA", "ANVA")),
)
_REDACT_HINT_GROUPS = tuple(
    (first, tuple(h for h in _REDACT_HINTS if h[0] == first))
    for first in dict.fromkeys(h[0] for h in _REDACT_HINTS)
)


def register_secret(value) -> None:
    """Mask this exact value everywhere from now on (configured model keys, M-17)."""
    if value and len(str(value)) >= 6:
        _EXTRA.add(str(value))


def redact_text(value: str) -> str:
    result = str(value)
    for sec in _EXTRA:
        if sec in result:
            result = result.replace(sec, MASK)
    if result.isascii():
        lowered = result.lower()
        if not any(first in lowered and any(h in lowered for h in hints)
                   for first, hints in _REDACT_HINT_GROUPS):
            return result
    for pattern, replacement in _PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def _redact_pem(text: str, in_pem: bool) -> tuple[str, bool]:
    parts, pos = [], 0
    while pos < len(text):
        if in_pem:
            end = _PEM_END.search(text, pos)
            if not end:
                return "".join(parts), True
            pos, in_pem = end.end(), False
            continue
        begin = _PEM_BEGIN.search(text, pos)
        if not begin:
            parts.append(redact_text(text[pos:]))
            break
        parts.append(redact_text(text[pos:begin.start()]))
        parts.append(PRIVATE_KEY_MASK)
        end = _PEM_END.search(text, begin.end())
        if end:
            pos = end.end()
        else:
            pos, in_pem = len(text), True
    return "".join(parts), in_pem


def redact_stream(src: BinaryIO, dst: BinaryIO) -> bool:
    """Redact line-aligned chunks; return whether the stream changed."""
    overlap = max((len(sec.encode("utf-8")) - 1 for sec in _EXTRA), default=0)
    pending, in_pem, changed = b"", False, False
    while chunk := src.read(REDACT_CHUNK_BYTES):
        data = pending + chunk
        target = max(0, len(data) - overlap)
        split = data.rfind(b"\n", 0, target) + 1
        pending = data[split:]
        text = data[:split].decode("utf-8", "replace")
        red, in_pem = _redact_pem(text, in_pem)
        changed = changed or red != text
        if red:
            dst.write(red.encode("utf-8"))
    if pending:
        text = pending.decode("utf-8", "replace")
        red, _ = _redact_pem(text, in_pem)
        changed = changed or red != text
        if red:
            dst.write(red.encode("utf-8"))
    return changed


def redact(value: Any) -> Any:
    """Recursively redact strings inside dicts / lists."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value
